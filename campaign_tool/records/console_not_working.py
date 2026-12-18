"""Home's "Not working yet" list (AGE-894): each go-live pipeline step that does not run for real yet, in plain words
(AGE-3184): its name, what happens next and who does it. Read-only, from the same ledger /golive shows; a fault reads as
unknown, never as "everything works". Stage numbers and states stay on /golive under Technical details."""
from datetime import datetime, timezone

from . import golive_evidence, golive_ledger
from .outcomes.reading import esc

REASONS = {
    "blocked": "Stopped: a practice run or check failed.",
    "rehearsal": "Next: a practice run.",
    "gate": "Next: a check before it goes live.",
    "live": "Next: its first real run.",
    "output": "Next: a real run that produces a result.",
}


def reason(row):
    """One plain sentence for a step that does not run for real yet."""
    if row["state"] == "BLOCKED":
        return REASONS["blocked"]
    if row["next"] == "live" and row["live"].get("reason") == "AGGREGATE_ONLY":
        return REASONS["output"]
    return REASONS.get(row["next"], REASONS["live"])


def load(run_report_path, now=None):
    """{"state": "ok", "rows": [...], "total": n} for the pipeline steps, or {"state": "unavailable", "code": ...}.

    Rows keep the catalogue order with stopped steps first; "name" and "who" are the plain words /golive uses."""
    from .console_oversight import _target
    from .console_page_golive import _name, _reports, _who

    target = _target(run_report_path)
    if target is None:
        return {"state": "unavailable", "code": "golive_not_configured"}
    now = now or datetime.now(timezone.utc)
    try:
        rows = golive_ledger.build(_reports(target / "reports", now), golive_evidence.load(target / "golive-evidence"), now)
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return {"state": "unavailable", "code": "golive_unreadable"}
    pipeline = [row for row in rows if row["pipeline"]]
    left = sorted((row for row in pipeline if row["state"] != "LIVE"), key=lambda row: row["state"] != "BLOCKED")
    return {"state": "ok", "total": len(pipeline), "rows": [
        {"stage": row["stage"], "name": _name(row), "reason": reason(row), "who": _who(row),
         "stopped": row["state"] == "BLOCKED"} for row in left]}


# AGE-3184: the section heading already says "Not working yet"; the old line repeated it as a label ("Not working yet:
# unknown.") before the reason. One plain sentence says what is not known and why, never "everything works".
UNKNOWN = {"golive_not_configured": "We cannot tell which steps are not working yet. This console does not record "
                                    "their progress.",
           "golive_unreadable": "We could not read which steps are not working yet. This does not mean that "
                                "everything works."}


def render(state):
    if state.get("state") == "ok" and not state.get("rows"):
        # AGE-3184 live 12-17: "Not working yet" over "Everything runs for real." said the opposite of its one line.
        return '<section id="not-working"><h2>Everything runs for real</h2></section>'
    out = ['<section id="not-working"><h2>Not working yet</h2>']
    if state.get("state") != "ok":
        out.append('<p role="status">%s</p>' % esc(
            UNKNOWN.get(state.get("code"), UNKNOWN["golive_unreadable"])))
        return "".join(out + ['</section>'])
    rows = state["rows"]
    # A plain list of what does not work yet, not a progress count (G 11-29: no build progress on Home). Only a stopped
    # step or one that waits for G stays open (G 12-12: details collapsed); the rest fold into one line.
    top = [row for row in rows if row.get("stopped") or row["who"] == "you"]
    rest = [row for row in rows if row not in top]
    out.append(_list(top) if top else '<p>Nothing here needs you.</p>')
    if rest:
        out.append('<details><summary>%s\u00a0·\u00a0%d</summary>%s</details>' % (
            "Other steps not running yet" if top else "Steps not running yet", len(rest), _list(rest)))
    return "".join(out + ['</section>'])


def _list(rows):
    return '<ul class="stage-list" role="list">%s</ul>' % "".join(
        '<li><strong>%s</strong><span>%s</span><span class="muted">Who: %s.</span></li>' % (
            esc(row["name"]), esc(row["reason"]), esc(row["who"])) for row in rows)
