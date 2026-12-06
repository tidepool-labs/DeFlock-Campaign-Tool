"""Home's "Not working yet" list (AGE-894): each go-live pipeline stage that is not LIVE, with one plain sentence and its
owner. Read-only, from the same ledger /golive shows; a fault reads as unknown, never as "everything works"."""
from datetime import datetime, timezone

from . import golive_catalog, golive_evidence, golive_ledger
from .outcomes.reading import esc

OWNERS = {"pipeline": "the records pipeline", "operator": "the operator", "G": "G",
          "flock-coordinator": "the Flock coordinator"}
REASONS = {
    "blocked": "Its last check failed, so it is stopped until the owner fixes it.",
    "rehearsal": "Built, but not yet practised end to end.",
    "gate": "Practised; waiting for its go-live check.",
    "live": "Practised and checked; waiting for its first real run.",
    "output": "Practised and checked; waiting for a real run that produces its output.",
}


def reason(row):
    """One plain sentence for a stage that is not LIVE."""
    if row["state"] == "BLOCKED":
        return REASONS["blocked"]
    if row["next"] == "live" and row["live"].get("reason") == "AGGREGATE_ONLY":
        return REASONS["output"]
    return REASONS.get(row["next"], REASONS["live"])


def load(run_report_path, now=None):
    """{"state": "ok", "rows": [...], "total": n} for the pipeline stages, or {"state": "unavailable", "code": ...}."""
    from .console_oversight import _target
    from .console_page_golive import _reports

    target = _target(run_report_path)
    if target is None:
        return {"state": "unavailable", "code": "golive_not_configured"}
    now = now or datetime.now(timezone.utc)
    try:
        rows = golive_ledger.build(_reports(target / "reports", now), golive_evidence.load(target / "golive-evidence"), now)
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return {"state": "unavailable", "code": "golive_unreadable"}
    pipeline = [row for row in rows if row["pipeline"]]
    return {"state": "ok", "total": len(pipeline), "rows": [
        {"stage": row["stage"], "label": row["label"], "reason": reason(row),
         "owner": OWNERS.get(golive_catalog.STAGES[row["stage"]].owner, golive_catalog.STAGES[row["stage"]].owner)}
        for row in pipeline if row["state"] != "LIVE"]}


UNKNOWN = {"golive_not_configured": "Stage status is not connected on this console.",
           "golive_unreadable": "Stage status could not be read."}


def render(state):
    out = ['<section id="not-working"><h2>Not working yet</h2>']
    if state.get("state") != "ok":
        out.append('<p role="status">Not working yet: unknown. %s</p>' % esc(
            UNKNOWN.get(state.get("code"), "Stage status could not be read.")))
        return "".join(out + ['</section>'])
    rows = state["rows"]
    if not rows:
        out.append('<p>Every stage is working.</p>')
    else:
        # A plain list of what does not work yet, not a progress count (G 11-29: no build progress on Home).
        out.append('<ul class="stage-list" role="list">')
        for row in rows:
            out.append('<li><strong>Stage %s · %s</strong><span>%s</span><span class="muted">Owner: %s</span></li>' % (
                esc(row["stage"]), esc(row["label"]), esc(row["reason"]), esc(row["owner"])))
        out.append('</ul>')
    return "".join(out + ['</section>'])
