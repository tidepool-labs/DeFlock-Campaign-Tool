"""GET /golive: read-only progress from the go-live ledger."""
import os
import re
from datetime import datetime, timezone

from . import console_layout, console_runs_model, golive_catalog, golive_evidence, golive_ledger, golive_stages
from .outcomes.reading import esc

PATHS = ("/golive",)
NAV = None
_HEADINGS = ("Stage", "Name", "Rehearsed", "Gate", "Live", "State", "Next")
# Keep the same table and cells for the ledger reader and desktop. On phones,
# read each row vertically rather than putting Next behind two scroll areas.
_STYLE = """
.golive-table{min-width:48rem}
@media(max-width:699px){
  main .golive-table{min-width:0;overflow:visible}
  .golive-table caption,.golive-table tbody{display:block}
  .golive-table thead{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)}
  .golive-table tbody tr{display:grid;grid-template-columns:3rem minmax(0,1fr);
    border-top:2px solid #ccc;padding-block:.25rem}
  .golive-table td{border:0;overflow-wrap:anywhere}
  .golive-table td:nth-child(-n+2){font-weight:700}
  .golive-table td[data-label]{display:grid;grid-column:1/-1;
    grid-template-columns:6rem minmax(0,1fr);gap:.5rem}
  .golive-table td[data-label]::before{content:attr(data-label) / "";font-weight:600}
}
.steps{list-style:none;padding:0;margin:.25rem 0}.steps li{padding:.45rem 0;border-bottom:1px solid var(--line)}
.steps span{display:block;color:var(--muted);font-size:.95rem}.tech{font-size:.9rem;color:var(--muted)}
"""
# Match only the loader's file diagnostics, not its directory, run ID, or schema details.
_REPORT_FILE = re.compile(r'''(['"])([^/\\\r\n]+\.json)\1: (?:invalid report|unreadable report|duplicate run ID \w+)''')
_EVIDENCE_FILE = re.compile(r"([^/\\\r\n]+?\.json): ")


def _status(message, basename=None):
    detail = f" ({basename})" if basename else ""
    return f'<p role="status" class="diag">{esc(message + detail + ".")}</p>'


def _table(title, rows):
    # Explicit roles retain table semantics when mobile CSS changes display types.
    caption_id = title.lower().replace(" ", "-")
    headers = "".join(f'<th scope="col" role="columnheader">{label}</th>' for label in _HEADINGS)
    labels = ("", "", *(f' data-label="{label}"' for label in _HEADINGS[2:]))
    body = []
    for row in rows:
        stage = row["stage"]
        next_step = f'{row["next"]} ({golive_catalog.STAGES[stage].owner})' if row["next"] else "—"
        cells = (stage, row["label"], *(golive_ledger._cell(row[key]) for key in ("rehearsed", "gate", "live")),
                 row["state"], next_step)
        body.append('<tr role="row">' + "".join(f'<td role="cell"{label}>{esc(cell)}</td>'
                                                 for label, cell in zip(labels, cells)) + "</tr>")
    return (f'<h2>{title}</h2><div class="scroll" role="region" tabindex="0" aria-label="{title}">'
            f'<table class="golive-table" role="table" aria-labelledby="{caption_id}">'
            f'<caption id="{caption_id}">{title}</caption>'
            f'<thead role="rowgroup"><tr role="row">{headers}</tr></thead>'
            f'<tbody role="rowgroup">{"".join(body)}</tbody></table></div>')


def _reports(directory, now):
    # As on /stages, bound archive work and read through the same no-follow directory descriptor.
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with os.scandir(fd) as entries:
            for count, _ in enumerate((entry for entry in entries if entry.name.endswith(".json")), 1):
                if count > console_runs_model.FILE_LIMIT:
                    raise ValueError("report limit exceeded")
        return golive_stages.load_reports(f"/proc/self/fd/{fd}/.", now=now)
    finally:
        os.close(fd)


def _evidence(run_report_path, *, reply_id=None, mail=None):
    """(plain words, Technical details) for the page: the plain progress first, the old ledger kept for checking."""
    from .console_oversight import _target  # Use the same target without a registry import cycle.

    target = _target(run_report_path)
    if target is None:
        return (_box("Not set up", "Progress is not recorded on this console."),
                _status("Go-live evidence is not configured on this console"))
    now = datetime.now(timezone.utc)
    try:
        reports = _reports(target / "reports", now)
    except (OSError, ValueError, RecursionError) as exc:
        match = _REPORT_FILE.fullmatch(str(exc))
        return UNREAD, _status("Go-live reports unavailable", match[2] if match and match[2].isprintable() else None)
    try:
        evidence = golive_evidence.load(target / "golive-evidence")
    except (OSError, ValueError) as exc:
        match = _EVIDENCE_FILE.match(str(exc))
        return UNREAD, _status("Go-live evidence unavailable", match[1] if match and match[1].isprintable() else None)

    rows = golive_ledger.build(reports, evidence, now)
    return _plain(rows, reply_id=reply_id, mail=mail), (f'<p role="status">{esc(golive_ledger._summary(rows))}</p>'
                          + f'<p>{esc(golive_ledger.proof_summary(golive_ledger.proven_count(rows)))}. Human acceptance '
                          "is separate.</p>"
                          + _table("Pipeline stages", (row for row in rows if row["pipeline"]))
                          + _table("Console stages", (row for row in rows if not row["pipeline"])))


# Plain words (AGE-3184): what each step is and who does its next part. Stage numbers, states, run ids and the
# evidence columns stay in the old tables under Technical details.
PURPOSE = "Which parts of the records system already run for real. This page only shows progress; it starts nothing."
UNREAD = ('<p role="status" class="diag">We could not read the progress. This does not mean that nothing runs for '
          "real.</p>")
NAMES = {"1": "Sending requests", "2": "Reading incoming email", "3": "Starting work when documents arrive",
         "4": "Downloading from agency portals", "5": "Saving documents and reading their text",
         "6": "Reading scanned pages", "7": "Filing documents", "8": "Checks before results",
         "9": "Agency fact sheets", "10": "Policy comparison", "11": "Suggesting what is still missing",
         "12": "Received documents and timeline", "13": "Reply drafts for your approval",
         "14": "Follow-up drafts when an agency is late", "15": "Automatic follow-ups", "16": "Findings",
         "17": "Website updates on the test site", "17b": "Public website", "18": "Schedules and monitoring",
         "19": "Backups", "20": "Signing keys for approvals", "A1": "This console", "A2": "Copying data to the console",
         "A3": "New console", "A4": "Console sign-in", "A5": "Applying your decisions", "A6": "Signing on your phone",
         "A7": "Online console"}
WHO = {"G": "you", "operator": "the team", "pipeline": "the system", "flock-coordinator": "the records coordinator"}
# AGE-3184 live census 12-17: "Console sign-in Next: its check." did not say which check. The gate is the check made
# before a step goes live (golive_catalog: attended gate), in the words Home's "Not working yet" list uses.
NEXT = {"rehearsal": "Next: a practice run.", "gate": "Next: a check before it goes live.",
        "live": "Next: its first real run."}


def _box(head, text, button=""):
    return '<section class="task"><h2>%s</h2><p>%s</p>%s</section>' % (esc(head), esc(text), button)


def _name(row):
    return NAMES.get(row["stage"], row["label"])


def _who(row):
    rule = golive_catalog.STAGES.get(row["stage"])
    return WHO.get(rule.owner if rule else None, "the team")


def _failed(row):
    return row["state"] == "BLOCKED" or "fail" in (row.get("rehearsed", {}).get("status"),
                                                    row.get("gate", {}).get("status"))


def _step(row):
    """One sentence for a step that is not finished. A step can run for real while its practice run or check is
    still missing or failed (the ledger lets live proof stand ahead of them); it still needs that part."""
    if row["state"] == "BLOCKED":
        return "Blocked: a practice run or check failed."
    if row["state"] != "LIVE":
        return NEXT.get(row["next"], "")
    part = {"rehearsal": "practice run", "gate": "check"}.get(row["next"], "first real run")
    column = {"rehearsal": "rehearsed", "gate": "gate"}.get(row["next"])
    done = "failed" if column and row.get(column, {}).get("status") == "fail" else "is still to do"
    return "Runs for real, but its %s %s." % (part, done)


def _reply_to_review(source):
    """A pending, checked referral is actionable on Approve even before the first live placement."""
    from . import approval_queue, ask_gate, ask_ledger, console_page_approve, referral_replies
    if source is None:
        return None
    try:
        rows = [r for r in source.queue_rows() if referral_replies.marked(r)
                and console_page_approve._awaiting(r) and approval_queue.HEX64.fullmatch(r["id"])]
        if rows:
            data = source.ask_history()
            return next((r["id"] for r in rows if ask_gate.eligible(data, r)), None)
    except ask_ledger.ERRORS:
        return None


def _plain(rows, *, reply_id=None, mail=None):
    """One task box (how many records steps run for real, and what waits for G), then what is left, worst first.
    What is left is every step with an open part (row["next"]), including one that already runs for real."""
    pipeline = [row for row in rows if row["pipeline"]]
    live = sum(row["state"] == "LIVE" for row in pipeline)
    left = [row for row in rows if row["state"] != "LIVE" or row["next"] is not None]
    def needs_reply(row):
        return reply_id is not None and row["stage"] == "13" and row["next"] == "live" and not _failed(row)

    yours = [row for row in left if _who(row) == "you" or needs_reply(row)]
    count = "%d of %d records steps run for real." % (live, len(pipeline))
    if yours:
        box = _box("Needs you", "%s %d %s for you: %s." % (
            count, len(yours), "step waits" if len(yours) == 1 else "steps wait",
            ", ".join(_name(row).lower() for row in yours)),
            '<a class="task-primary" href="#left">See what is left</a>')
    elif reply_id is not None:
        box = _box("Needs you", count + " A reply to an agency is ready for your decision.",
                   '<a class="task-primary" href="/approve?id=%s">Review the reply</a>' % esc(reply_id))
    elif mail and mail["state"] != "ok":
        box = _box("Check incoming mail", count + " The team needs to check that agency email reaches What happened.",
                   '<a class="task-primary" href="/timeline">Open What happened</a>')
    elif left:
        box = _box("Nothing needs you", count + " The team and the system handle the rest.")
    else:
        box = _box("All done", "Every step runs for real.")
    lines = []
    for row in sorted(left, key=lambda row: 0 if _failed(row) else 1):  # failed first, else catalogue order
        if needs_reply(row):
            lines.append('<li><strong>%s</strong><span><a href="/approve?id=%s">Review the reply</a>. '
                         'After approval, its placement in Drafts still needs verification.</span></li>'
                         % (esc(_name(row)), esc(reply_id)))
        else:
            lines.append("<li><strong>%s</strong><span>%s Who: %s.</span></li>" % (
                esc(_name(row)), esc(_step(row)), esc(_who(row))))
    out = [box]
    if lines:
        out.append('<section id="left"><h2>What is left</h2><ul class="steps">%s</ul></section>' % "".join(lines))
    done = [row for row in rows if row["state"] == "LIVE"]
    if done:
        out.append('<details><summary>Running for real\u00a0·\u00a0%d</summary><ul class="steps">%s</ul></details>' % (
            len(done), "".join("<li>%s</li>" % esc(_name(row)) for row in done)))
    return "".join(out)


def serve(handler):
    if handler.path.partition("?")[0] not in PATHS:
        return False
    reply = _reply_to_review(handler.options.get("source"))
    from . import mail_coverage
    mail = mail_coverage.for_page(handler.options)
    plain, tech = _evidence(handler.options.get("run_report_path"), reply_id=reply, mail=mail)
    plain = mail_coverage.banner(mail) + plain
    body = ('<h1>Go-live</h1><p class="purpose">%s</p>%s<details class="tech"><summary>Technical details</summary>'
            "<p>Read-only. Evidence shows recorded progress; it does not authorize a stage to run.</p>%s</details>"
            % (esc(PURPOSE), plain, tech))
    handler._send(200, console_layout.start("Go-live", page_style=_STYLE, task=True) + body +
                  console_layout.run_details("<p>Progress is read when this page opens.</p>") + console_layout.END + "\n")
    return True
