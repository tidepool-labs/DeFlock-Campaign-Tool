"""GET /coverage: processing coverage of the newest run and its trend over the newest valid runs (DF1117L-04).

Read-only. The reports come from the run-history reader (``console_runs_model``) and every count from
``run_coverage.coverage_counts``, the sole home of the coverage contract. Processing metadata only: not evidence
review, approval or proof that records were read. ``None`` (unknown) is never shown as zero or blank. Plain words first
(AGE-3184): the newest update's counts in words with the change since the update before, one button to that update;
the 30-run table, run modes and change marks sit under Technical details."""
import urllib.parse
from datetime import datetime, timezone

from . import console_layout, console_page_runs as runs, console_runs_model as model, run_coverage
from .outcomes.reading import esc

PATHS = ("/coverage",)
NAV = ("Coverage", 15)
COUNTS = (("adopted", "Adopted", "Records adopted in total, not counting those held with a recorded adoption gap."),
          ("adopted_this_run", "Adopted this run", "Records the adoption step produced in this run."),
          ("coded_gap", "Coded gaps", "Messages held back with a recorded adoption-gap code."),
          ("awaiting_ocr", "Awaiting OCR", "Units the extraction step reported as waiting for OCR."),
          ("portal_held", "Portal held", "Items the portal step deferred or held (dry run only, not found, blocked or pending)."))
UNKNOWN = "unknown"
STUB = "Stub run"
MARKS = {1: "\u2191 up", -1: "\u2193 down", 0: "= same"}
PURPOSE = "How many records the system has added, and how many are held back or still waiting."
WORDS = (("adopted", "Records added in all"), ("adopted_this_run", "Added in this update"),
         ("coded_gap", "Held back with a known problem"), ("awaiting_ocr", "Waiting for text recognition"),
         ("portal_held", "Waiting at records portals"))
STYLE = """
.counts{list-style:none;padding:0;margin:.5rem 0}.counts li{display:grid;grid-template-columns:1fr auto;gap:.1rem 1rem;
    padding:.55rem 0;border-bottom:1px solid var(--line)}.counts strong{text-align:right}
.counts .change{grid-column:1/-1;color:var(--muted);font-size:.9rem}.tech{font-size:.9rem;color:var(--muted)}
"""


def _show(value):
    return UNKNOWN if value is None else str(value)


def _mark(new, old):
    """Change mark of a count against the older run's; none when either side is unknown."""
    return "" if new is None or old is None else " <small>%s</small>" % MARKS[(new > old) - (new < old)]


def _run_url(report):
    return "/run?id=%s" % esc(urllib.parse.quote(report["run_id"]))


def _row(report, now, older):
    started = datetime.strptime(report["started_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).astimezone(runs.ZONE)
    mode = esc(now["mode"]) + (" <strong>%s</strong>" % STUB if now["stub"] else "")
    if older is not None and (now["stub"] or older["stub"] or now["mode"] != older["mode"]):
        mode += " <small>Not comparable to previous run</small>"
        older = None
    cells = [esc(started.strftime("%Y-%m-%d %H:%M %Z")), mode]
    cells += [_show(now[key]) + (_mark(now[key], older[key]) if older is not None else "") for key, _, _ in COUNTS]
    cells.append('<a href="%s">Details</a>' % _run_url(report))
    return "<tr>%s</tr>" % "".join("<td>%s</td>" % c for c in cells)


def _latest(now):
    items = "".join("<dt>%s: %s</dt><dd>%s</dd>" % (esc(label), _show(now[key]), esc(text)) for key, label, text in COUNTS)
    items += "<dt>Mode: %s</dt><dd>How the engine ran this report.</dd>" % esc(now["mode"])
    items += "<dt>%s</dt><dd>%s</dd>" % ((STUB, "A stub backend was used, so these counts are not evidence of real processing.") if now["stub"] else (
        "Stub backend: none reported", "No stub backend was reported for this run."))
    return "<h2>Newest run</h2><dl>%s</dl>" % items


def comparable(now, older):
    """The older run's counts when the two can be compared (same mode, neither a test stand-in), else None."""
    if older is None or now["stub"] or older["stub"] or now["mode"] != older["mode"]:
        return None
    return older


def change(new, old):
    """'Up 2 since the update before.'; "" when either side is not known."""
    if new is None or old is None:
        return ""
    if new == old:
        return "Same as the update before."
    return "%s %d since the update before." % ("Up" if new > old else "Down", abs(new - old))


def _count(label, new, old):
    moved = change(new, old) if old is not None else ""
    return "<li>%s <strong>%s</strong>%s</li>" % (esc(label), "not known" if new is None else new,
                                                 ' <span class="change">%s</span>' % moved if moved else "")


def _plain(report, now, older):
    older = comparable(now, older)
    facts = [runs.when(runs.start_time(report)), runs.started_by(report)]
    # AGE-3184 live census 12-15: all five counts read "Same as the update before." When every count is known and
    # none moved, that is said once under the list; any move keeps the per-count words.
    same = older is not None and all(now[key] is not None and now[key] == older[key] for key, _ in WORDS)
    lines = "".join(_count(label, now[key], None if same or not older else older[key]) for key, label in WORDS)
    after = "<p>No change since the update before.</p>" if same else ""
    stub = ("<p><strong>This update used a test stand-in, so these counts are not real.</strong></p>" if now["stub"] else "")
    return ('<section class="task"><h2>Last update: %s</h2><p>%s</p><a class="task-primary" href="%s">See what happened</a>'
            '</section>%s<ul class="counts">%s</ul>%s' % (esc(" · ".join(f for f in facts if f)), esc(runs.summary(report)),
                                                          _run_url(report), stub, lines, after))


def _tech(rows):
    return '<details class="tech"><summary>Technical details</summary>%s</details>' % "".join(rows)


def render(history):
    body = ["<h1>Coverage</h1>", '<p class="purpose">%s</p>' % esc(PURPOSE)]
    state = history["state"]
    if state == "not_configured":
        body.append('<p role="status">This console does not show coverage.</p>')
        body.append(_tech(['<p>coverage: not configured on this console</p>']))
    elif state != "ok":
        body.append('<p role="status" class="diag">Coverage could not be read. This does not mean nothing was processed.</p>')
        body.append(_tech(["<p>Coverage: unavailable (%s): %s.</p>" % (
            esc(history["code"]), esc(runs.UNAVAILABLE.get(history["code"], "it could not be read")))]))
    else:
        reports, skipped = history["reports"], history["skipped"]
        counts = [run_coverage.coverage_counts(r) for r in reports[:runs.SHOWN + 1]]  # the extra one only baselines the last row
        tech = []
        if reports:
            body.append(_plain(reports[0], counts[0], counts[1] if len(counts) > 1 else None))
            rows = "".join(_row(r, counts[i], counts[i + 1] if i + 1 < len(counts) else None) for i, r in enumerate(reports[:runs.SHOWN]))
            heads = ("Started (Pacific)", "Mode") + tuple(label for _, label, _ in COUNTS) + ("Run",)
            tech.append(_latest(counts[0]))
            tech.append('<div class="scroll" role="region" tabindex="0" aria-label="Coverage by run"><table style="min-width:60rem">'
                        "<caption>Newest %d valid runs; change marks compare with the run before</caption><thead><tr>%s</tr></thead>"
                        "<tbody>%s</tbody></table></div>" % (runs.SHOWN, "".join('<th scope="col">%s</th>' % esc(h) for h in heads), rows))
        elif skipped:
            body.append("<p>No usable reports to show.</p>")
            tech.append("<p>Coverage: no valid reports to show.</p>")
        else:
            body.append("<p>No finished updates yet.</p>")
            tech.append("<p>Coverage: no completed runs yet.</p>")
        if skipped:
            body.append("<p>%d report%s could not be used and %s not shown.</p>" % (
                skipped, "" if skipped == 1 else "s", "is" if skipped == 1 else "are"))
        tech.append('<p role="status">Older valid runs not listed: %d. Reports not shown: %d (invalid or finished in the future).</p>' % (
            max(0, len(reports) - runs.SHOWN), skipped))
        body.append(_tech(tech))
    return (console_layout.start("Coverage", NAV[0], page_style=STYLE, task=True) + "\n".join(body) + "\n" +
            console_layout.run_details("<p>Processing counts only: not evidence review or approval. A finished run is "
                                       "machine-valid, not semantically accepted.</p>") + console_layout.END + "\n")


def serve(handler):
    if handler.path != "/coverage":  # a query is not part of this page
        return False
    handler._send(200, render(model.load_history(handler.options.get("run_report_path"))))
    return True
