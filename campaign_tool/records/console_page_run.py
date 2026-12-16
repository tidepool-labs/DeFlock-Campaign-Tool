"""GET /run?id=RUN_ID: one finished run explained stage by stage in plain words (DFCON17-03).

Read-only. The run is looked up by id inside the validated history of DFCON17-02 (``console_runs_model``); the id
is a key, never a path. Shows only whitelisted report fields (state, code sentence, counts, needs-G items,
new-data counts, notify outcome), never paths, log lines or raw metadata. A valid report is machine-valid
evidence, not semantic acceptance of the run's outputs. Plain words first (AGE-3184): how the run went, the steps
with problems, what needs G and what came in; the run id, codes, counts and gap tables sit under Technical details.
"""
import urllib.parse
from datetime import datetime, timezone

from . import console_codes, console_layout, console_page_runs as runs, console_runs_model as model, run_report
from .outcomes.reading import esc

PATHS = ("/run",)
NAV = None  # reached from the Run history page's Details links
SEVERITY = {"info": "for information", "action": "needs action", "blocking": "blocking"}
COUNTS = ("input", "output", "failed", "skipped")
NEW_DATA = ("documents", "pages", "extracted_units", "portal_releases", "request_status_changes")
PURPOSE = "One check for new records: how it went, and anything that needs you."
NEW_WORDS = {"documents": ("document", "documents"), "pages": ("page", "pages"),
             "extracted_units": ("passage read", "passages read"),
             "portal_releases": ("file from a records portal", "files from records portals"),
             "request_status_changes": ("request changed status", "requests changed status")}
STYLE = """
.steps{padding-left:1.1rem;margin:.25rem 0 .5rem}.steps li{margin:.5rem 0}main>h2{margin-top:1.1rem}
.pager{display:flex;flex-wrap:wrap;gap:0 1.25rem;margin-top:.75rem}.tech{font-size:.9rem;color:var(--muted)}
"""
# AGE-3184 census 12-16: "A finished run is machine-valid evidence, not semantic acceptance." in G's words.
CAVEAT = "<p>A finished update means the computer finished its steps. It does not mean anyone checked the results.</p>"
WHERE = {"GATE_REVIEW_REQUIRED": ("/findings/review", "Review findings")}  # needs-G codes G clears on a console page


def parse(query):
    """The run id of a query that is exactly one ``id`` in the engine's grammar, else None (400)."""
    try:
        pairs = urllib.parse.parse_qsl(query, keep_blank_values=True, strict_parsing=bool(query), max_num_fields=4)
    except ValueError:
        return None
    if len(pairs) != 1 or pairs[0][0] != "id" or not model.RUN_ID_RE.fullmatch(pairs[0][1]):
        return None
    return pairs[0][1]


def sentence(code):
    """The code's sentence with the code itself beside it; an unmapped code is the code and 'no description yet'."""
    text = console_codes.explain(code)
    return "%s (%s)" % (text, code) if code in console_codes.CODES else text


def _pacific(stamp):
    when = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).astimezone(runs.ZONE)
    return when.strftime("%Y-%m-%d %H:%M:%S %Z")


def _notify(stage):
    """Said as 'sent' only when the notify stage says so; pending, skipped and failed are never worded as sent."""
    if stage["status"] == "ok":
        return "The summary notification was sent."
    if stage["error_code"] == "NOTIFY_PENDING":
        return "Not sent yet: " + sentence(stage["error_code"])
    return "Not sent: " + (sentence(stage["error_code"]) if stage["error_code"] else "the notify stage did not complete.")


def _gaps(stage):
    """Delta/adoption: the coded adoption gaps recorded in the stage (DF1117L-06), read through run_report only.

    The disposition is the recorded bool, never current policy or stage status; counts are numbers, sentences escaped.
    """
    rows = run_report.adoption_gap_breakdown(stage)
    if rows is None:
        return "<p>breakdown not recorded by this engine</p>"
    if not rows:
        return "<p>No coded adoption gaps.</p>"
    rows = sorted(rows, key=lambda r: (-r["count"], r["code"], not r["accepted"]))
    return ("<table><caption>Adoption gaps</caption><thead><tr><th>Gap</th><th>Messages</th><th>Disposition</th></tr></thead>"
            "<tbody>%s</tbody></table>" % "".join("<tr><td>%s</td><td>%d</td><td>%s</td></tr>" % (
                esc(sentence(r["code"])), r["count"], "accepted" if r["accepted"] else "blocking") for r in rows))


def _stage(anchor, label, stage, report):
    body = ["<h2>%s</h2>" % label]
    body.append("<p>%s</p>" % (esc(sentence(stage["error_code"])) if stage["error_code"] else "No problem reported."))
    body.append("<p>Counts: %s.</p>" % ", ".join("%s %d" % (key, stage["counts"][key]) for key in COUNTS))
    items = [i for i in report["needs_g"] if i["stage"] == stage["name"]]
    if items:
        body.append("<p>Needs attention:</p><ul>%s</ul>" % "".join("<li>%s: %s, %d</li>" % (
            esc(sentence(i["code"])), esc(SEVERITY.get(i["severity"], i["severity"])), i["count"]) for i in items))
    if stage["name"] in run_report.GAP_STAGES:
        body.append(_gaps(stage))
    if stage["name"] == "notify":
        body.append('<p role="status">%s</p>' % esc(_notify(stage)))
    return '<section id="%s">%s</section>' % (anchor, "".join(body))


def _link(label, report):
    if report is None:
        return esc(label) + ": none"
    return '<a href="/run?id=%s">%s</a>' % (esc(urllib.parse.quote(report["run_id"])), esc(label))


def _step(name):
    words = runs.step(name)
    return words[:1].upper() + words[1:]


def _what_happened(stages):
    """One line per step that did not simply work, in run order; steps skipped only because an earlier one failed
    are one line, and the steps that worked are counted, never listed."""
    lines, after_failure = [], 0
    for stage in stages:
        status, code = stage["status"], stage["error_code"]
        if status == "skipped" and code == "UPSTREAM_FAILED":
            after_failure += 1
        elif status in ("fail", "warn", "skipped"):
            verb = {"fail": "failed", "warn": "had a warning", "skipped": "was skipped"}[status]
            reason = " " + esc(console_codes.plain(code)) if code else ""
            if status == "skipped" and not code:
                reason = " No reason was given."
            lines.append("<li><strong>%s %s.</strong>%s</li>" % (esc(_step(stage["name"])), verb, reason))
    if after_failure:
        lines.append("<li>%d later step%s skipped because of this.</li>" % (
            after_failure, " was" if after_failure == 1 else "s were"))
    worked = sum(stage["status"] == "ok" for stage in stages)
    if not lines:
        return "<p>All %d steps worked.</p>" % worked
    tail = "<p>The other %d step%s worked.</p>" % (worked, "" if worked == 1 else "s") if worked else ""
    return '<h2>What happened</h2><ul class="steps">%s</ul>%s' % ("".join(lines), tail)


def _needs_you(report):
    """Action and blocking items, urgent first, each with its count; information-only items stay under Technical
    details. An item G works on a console page links there."""
    items = sorted((i for i in report["needs_g"] if i["severity"] in ("action", "blocking") and i["count"] > 0),
                   key=lambda i: i["severity"] != "blocking")
    if not items:
        return ""
    return '<h2>Needs you</h2><ul class="steps">%s</ul>' % "".join(
        "<li>%s%s <strong>Count: %d.</strong>%s</li>" % (
            "Urgent: " if i["severity"] == "blocking" else "", esc(console_codes.plain(i["code"])), i["count"],
            ' <a href="%s">%s</a>' % WHERE[i["code"]] if i["code"] in WHERE else "") for i in items)


def _came_in(report):
    """What came in; a failed run with nothing new never reads as a clean check that found nothing."""
    new_data = report["new_data"]
    parts = ["%d %s" % (new_data[k], NEW_WORDS[k][new_data[k] != 1]) for k in NEW_DATA if new_data[k]]
    if parts:
        return "<p>New this time: %s.</p>" % esc(", ".join(parts))
    return "<p>Nothing new was added.</p>" if report["overall_status"] == "fail" else "<p>Nothing new came in.</p>"


def _pager(reports, index):
    older = reports[index + 1] if index + 1 < len(reports) else None
    newer = reports[index - 1] if index else None
    links = [_link(label, report) for label, report in (("Older run", older), ("Newer run", newer)) if report]
    return '<nav aria-label="Neighbouring runs" class="pager">%s</nav>' % "".join(links + ['<a href="/runs">All runs</a>'])


def _technical(report):
    trigger = report.get("trigger") or (report["mode"] if report["mode"] in ("arrival", "manual") else "unknown")
    body = ["<p>Run %s. Started %s, finished %s (Pacific time). Trigger: %s. Overall: %s. Items to review: %d.</p>" % (
        esc(report["run_id"]), esc(_pacific(report["started_at"])), esc(_pacific(report["finished_at"])),
        esc(trigger), esc(report["overall_status"]), report["review_required_count"])]
    needs_attention = {item["stage"] for item in report["needs_g"]
                       if item["severity"] in ("action", "blocking") and item["count"] > 0}
    shortcuts, details = [], []
    for number, stage in enumerate(report["stages"], 1):
        anchor = "stage-%d" % number
        label = "%d. %s: %s" % (number, esc(stage["name"]), esc(stage["status"]))
        if stage["status"] in ("warn", "fail") or stage["name"] in needs_attention:
            shortcuts.append('<a href="#%s">%s</a>' % (anchor, label))
        details.append(_stage(anchor, label, stage, report))
    if shortcuts:
        body.append('<nav aria-label="Affected stages">Jump to: %s</nav>' % " · ".join(shortcuts))
    body += details
    body.append("<p>New data this run: %s.</p>" % ", ".join(
        "%s %d" % (k.replace("_", " "), report["new_data"][k]) for k in NEW_DATA))
    return '<details class="tech"><summary>Technical details</summary>%s</details>' % "\n".join(body)


def render(reports, index):
    report = reports[index]
    facts = [runs.when(runs.start_time(report)), runs.started_by(report), "took\u00a0" + runs.took(report["duration_seconds"])]
    body = ["<h1>Run details</h1>", '<p class="purpose">%s</p>' % esc(PURPOSE),
            '<section class="task"><h2>%s</h2><p>%s</p></section>' % (esc(" · ".join(f for f in facts if f)),
                                                                     esc(runs.summary(report))),
            _what_happened(report["stages"]), _needs_you(report), _came_in(report)]
    notify = next((s for s in report["stages"] if s["name"] == "notify"), None)
    if notify and notify["status"] == "ok":
        body.append("<p>The summary message was sent.</p>")
    body += [_pager(reports, index), _technical(report)]
    return _page("\n".join(b for b in body if b))


def _page(body):
    return (console_layout.start("Run details", runs.NAV[0], page_style=STYLE, task=True) + body + "\n" +
            console_layout.run_details(CAVEAT) + console_layout.END + "\n")


def unavailable(history):
    if history["state"] == "not_configured":
        shown, note = "This console does not show the update history.", "not configured on this console."
    else:
        shown = "The update history could not be read, so this run cannot be shown. This does not mean nothing ran."
        note = "unavailable (%s): %s." % (esc(history["code"]), esc(runs.UNAVAILABLE.get(history["code"], "it could not be read")))
    return _page('<h1>Run details</h1><p role="status" class="diag">%s</p><p><a href="/runs">All runs</a></p>'
                 '<details class="tech"><summary>Technical details</summary><p>Run history: %s</p></details>' % (shown, note))


def serve(handler):
    ident = parse(urllib.parse.urlsplit(handler.path).query)
    if ident is None:
        handler._fail(400)
        return True
    history = model.load_history(handler.options.get("run_report_path"))
    if history["state"] != "ok":
        handler._send(200, unavailable(history))
        return True
    index = next((i for i, r in enumerate(history["reports"]) if r["run_id"] == ident), None)
    if index is None:
        handler._fail(404)
    else:
        handler._send(200, render(history["reports"], index))
    return True
