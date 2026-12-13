"""Admin console Screens A and B: the Board across agencies and one agency's timeline (REC-CON-1).

Read-only view over one run's ``outcomes/timeline.json`` (REC-TL-1), with the tier-1 line from the response
items (REC-ITEM-1) and release-link expiry (REC-LINK-1). Each source fails alone and is named unavailable;
nothing is created, fetched, sent, approved or published. Agencies, requests and clocks are data read from
those files; nothing here is specific to one campaign. Overdue marks are the labelled arithmetic from the
timeline, never a legal finding.

  records panel  ->  GET /board[?filter=overdue|waiting|ours|closed]   (Screen A)
                     GET /agency?agency=ID                              (Screen B)
"""
import hashlib
import json
import os
import re
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .. import law
from . import campaign_config, agency_retention, deadline_calc, denial_log, followup_clock
from . import console_documents as cd
from .outcomes import release_links as _rl
from .outcomes import timeline as _tl
from .outcomes.reading import esc
from . import console_layout, console_followups
from . import console_page_comparison as _pc, console_page_facts as _pf

FILTERS = {"all": "All", "overdue": "Overdue", "waiting": "Waiting on agency", "ours": "Ball in our court",
           "closed": "Closed"}
OURS = ("G", "coordinator")
CONTACT_SOURCES = ("received_item", "outbox_receipt", "manual")
# Drafts are ours; a promised date is a date the agency stated, not a contact on that day.
NOT_CONTACT = ("draft", "promised date", "hand note")
EXPIRING_DAYS = 14
RETENTION_FILE = "agency-retention.csv"  # per campaign: <project>/agency-retention.csv, never the repo's pilot copy
RETENTION_ABSENT = "No retention statements recorded for this campaign (agency-retention.csv in the project folder)."
READING_LABEL = "Machine reading and reviewed rows; review required; not a legal finding."
# CON-HOME-2's clock-basis vocabulary: a recorded receipt is dated, a submission proxy is inferred.
BASIS_WORD = {"recorded_receipt": "DATED", "submission_proxy": "INFERRED"}
LABEL = "Private; review required. Overdue marks are arithmetic on our records, not a legal finding."
COMPUTED_LEGEND = ("COMPUTED = date arithmetic from the law package (Gov. Code § 7922.535), not a legal finding. "
                   "UNVERIFIED = dates could not be verified against the law package and register.")
# Only the California package has its citation here; any other package is named by its id.
OTHER_LEGEND = ("COMPUTED = date arithmetic from the law package (%s), not a legal finding. "
                "UNVERIFIED = dates could not be verified against the law package and register.")


def _str_or_none(value):
    return value is None or type(value) is str


def _event_ok(e):
    if type(e) is not dict or type(e.get("type")) is not str:
        return False
    if not all(_str_or_none(e.get(k)) for k in ("date", "summary", "draft_status")):
        return False
    if not (e.get("source") is None or type(e.get("source")) is dict):
        return False
    dates = e.get("new_dates")
    return dates is None or (type(dates) is list and all(type(d) is str for d in dates))


def _mark_ok(m):
    return (type(m) is dict and all(_str_or_none(m.get(k)) for k in ("kind", "date", "basis"))
            and type(m.get("label")) is str)


def _request_ok(r):
    if type(r) is not dict or not all(_str_or_none(r.get(k)) for k in (
            "agency_key", "agency", "request_id", "ledger_request_id", "stage")):
        return False
    for key in ("clocks", "extension_chain"):
        if not (r.get(key) is None or type(r.get(key)) is dict):
            return False
    if not _str_or_none((r.get("clocks") or {}).get("basis")):
        return False
    dates = (r.get("extension_chain") or {}).get("new_dates")
    if not (dates is None or (type(dates) is list and all(type(d) is str for d in dates))):
        return False
    if not (r.get("issues") is None or type(r.get("issues")) is list):
        return False
    action = r.get("next_action")
    return (type(r.get("events")) is list and all(_event_ok(e) for e in r["events"])
            and type(r.get("overdue_marks")) is list and all(_mark_ok(m) for m in r["overdue_marks"])
            and type(action) is dict and _str_or_none(action.get("owner")) and _str_or_none(action.get("action")))


def _timeline_ok(doc):
    """The fields Screens A and B consume have the expected types; a bad timeline degrades alone."""
    return type(doc.get("requests")) is list and all(_request_ok(r) for r in doc["requests"])


def load(project, run_id):
    """Timeline plus the sources Screen A summarises. Each key is {'state','doc'|'code'}."""
    run_dir = cd._check_run(project, run_id)
    timeline = cd._read(run_dir / "outcomes" / "timeline.json", _tl.SCHEMA)
    doc = timeline.get("doc")
    if doc is not None and (doc.get("run_id") != run_id or not _timeline_ok(doc)):
        timeline = {"state": "unavailable", "code": "run_mismatch" if doc.get("run_id") != run_id else "shape_invalid"}
    model = cd.load(project, run_id, pages=False)
    return {"run_id": run_id, "timeline": timeline, "links": model["links"], "tiers": model["tiers"],
            "refusals": denial_log.load(project, run_id), "retention": load_retention(project),
            "deadlines": computed_dates(project, run_id), "campaign": campaign_config.load(project),
            "received": model["received"], "proposals": model["proposals"],
            "aliases": model.get("aliases", {"state": "absent"})}


def load_retention(project):
    """``<project>/agency-retention.csv``: {'state': 'absent'} when missing, else {'state': 'ok', rows, problems}.

    The validator refuses symlinked, non-regular and oversized files as a ``file`` problem. Per-project inputs:
    ``agency-retention.csv`` has the header of ``agency_retention.HEADER``; the pilot's reviewed copy is
    ``data/slo-pilot/agency-retention.csv`` in the repository and is not read here.
    """
    path = Path(project) / RETENTION_FILE
    try:
        os.lstat(path)
    except FileNotFoundError:
        return {"state": "absent"}
    except OSError:
        pass  # present but unreadable: the validator reports it as a file problem
    rows, problems = agency_retention.load(path)
    return {"state": "ok", "rows": rows, "problems": problems}


def computed_dates(project, run_id):
    """Read the same run's register through the cited calculator; never infer verification."""
    try:
        register = followup_clock.read_register(project, run_id)
        package = law.load_package("us-ca")
        digest = hashlib.sha256(law.package_path("us-ca").read_bytes()).hexdigest()
        rows = deadline_calc.deadlines(register, package, digest)
        return {(r["agency_key"], r["request_id"]): r for r in rows}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, StopIteration, OverflowError):
        return {}


def computed_clock(model, row, name, value):
    calculated = model.get("deadlines", {}).get((row.get("agency_key"), row.get("request_id")), {})
    entry = calculated.get(name, {})
    basis = entry.get("label", "UNVERIFIED") if entry.get("date") == value else "UNVERIFIED"
    source = ("Gov. Code § 7922.535 via law package " + entry["package"].rsplit(" ", 1)[-1][:12]
              if entry.get("package") else "Gov. Code § 7922.535; law package unavailable")
    received = calculated.get("received", {})
    own = (row.get("clocks") or {}).get("basis")  # no calculator row: keep how the register's own clock was started
    start = ("from recorded receipt" if received.get("note") == "recorded receipt" or (not received and own == "recorded_receipt") else
             "from send date; receipt not recorded" if received.get("date") or (not received and own == "submission_proxy")
             else "receipt/send date not recorded")
    return basis, source, start


def sources(model):
    keys = ("timeline", "links", "tiers", "received") + (("aliases",) if model["aliases"]["state"] != "absent" else ())
    return {k: ({"state": "ok"} if model[k]["state"] == "ok" else dict(model[k])) for k in keys}


def _requests(model):
    return (model["timeline"].get("doc") or {}).get("requests", [])


def _day(value):
    return _tl._day(value)


def _tier1(model, row):
    for req in (model["tiers"].get("doc") or {}).get("requests", []):
        if req.get("agency_key") == row.get("agency_key") and req.get("request_id") in (
                row.get("request_id"), row.get("ledger_request_id")):
            return req["logs_and_audits"]["line"]
    return "not available"


def _live(row):
    return [e for e in row["events"] if not e.get("superseded")]


def _last_contact(row, today):
    days = [_day(e.get("date")) for e in _live(row)
            if (e.get("source") or {}).get("kind") in CONTACT_SOURCES and e.get("type") not in NOT_CONTACT]
    days = [d for d in days if d and d <= today]
    return (today - max(days)).days if days else None


def _promised(row):
    dates = sorted({d for e in _live(row) if e["type"] == "promised date" for d in e.get("new_dates") or [] if d})
    return dates[-1] if dates else None


def _pending(row):
    return sum(1 for e in _live(row) if e["type"] == "draft" and e.get("draft_status") == "pending")


def _received(model, row):
    """Received items for this request, agencies matched through the alias map; None when the list is unavailable."""
    if model.get("received", {}).get("state") != "ok":
        return None
    return sum(1 for i in cd._items(model)
               if cd._key(model, i.get("agency_id")) == row.get("agency_key")
               and i.get("request_id") in (row.get("request_id"), row.get("ledger_request_id")))


def board_rows(model, today):
    rows = []
    for r in _requests(model):
        owner = r["next_action"].get("owner")
        rows.append({
            "agency_key": r.get("agency_key"), "agency": r.get("agency") or r.get("agency_key"),
            "request_id": r.get("request_id"), "tier1": _tier1(model, r), "stage": r.get("stage"),
            "ledger_request_id": r.get("ledger_request_id"), "received": _received(model, r),
            "last_contact_days": _last_contact(r, today), "due": (r.get("clocks") or {}).get("due"),
            "basis": (r.get("clocks") or {}).get("basis"), "promised": _promised(r),
            "overdue": [m["label"] for m in r["overdue_marks"] if m.get("kind") != "unknown"],
            "clock_unknown": any(m.get("kind") == "unknown" for m in r["overdue_marks"]),
            "next_action": r["next_action"].get("action"), "owner": owner, "closed": bool(r.get("closed")),
            "drafts_pending": _pending(r)})
    # needs action first: overdue, then ball in our court, then waiting on agency, then closed
    rows.sort(key=lambda x: (x["closed"], not x["overdue"], x["owner"] not in OURS, x["agency_key"] or "",
                             x["request_id"] or ""))
    return rows


def keep(row, which):
    if which == "overdue":
        return bool(row["overdue"]) and not row["closed"]
    if which == "waiting":
        return row["owner"] == "agency" and not row["closed"]
    if which == "ours":
        return row["owner"] in OURS and not row["closed"]
    if which == "closed":
        return row["closed"]
    return True


def links_expiring(model, today):
    out = 0
    for link in (model["links"].get("doc") or {}).get("links", []):
        try:
            _, days = _rl.status(link, datetime(today.year, today.month, today.day, tzinfo=timezone.utc),
                                 warn_days=EXPIRING_DAYS)
        except (ValueError, KeyError, TypeError):
            continue
        if days is not None and 0 <= days <= EXPIRING_DAYS:
            out += 1
    return out


def counters(model, rows, today):
    return {"requests": len(rows), "overdue": sum(1 for r in rows if r["overdue"] and not r["closed"]),
            "drafts_pending": sum(r["drafts_pending"] for r in rows),
            "links_expiring_14d": links_expiring(model, today) if model["links"]["state"] == "ok" else None}


# ---- Screen B -----------------------------------------------------------------------------------------

def agency_view(model, agency):
    """Requests of one agency with clocks, stage ladder, marks, next action and events oldest first."""
    out = []
    for r in _requests(model):
        if r.get("agency_key") != agency:
            continue
        clocks = r.get("clocks") or {}
        live = _live(r)
        promised = sorted({d for e in live if e["type"] == "promised date" for d in e.get("new_dates") or [] if d})
        asks = []
        for req in (model["tiers"].get("doc") or {}).get("requests", []):
            if req.get("agency_key") == agency and req.get("request_id") in (r.get("request_id"), r.get("ledger_request_id")):
                asks = [{k: a.get(k) for k in ("ask_id", "tier", "tier_name", "state", "text")} for a in req["asks"]]
        out.append({"request_id": r.get("request_id"), "agency": r.get("agency") or agency, "stage": r.get("stage"),
                    "closed": bool(r.get("closed")), "clocks": clocks, "promised": promised,
                    "extension_chain": r.get("extension_chain") or {}, "overdue_marks": r["overdue_marks"],
                    "next_action": r["next_action"], "events": r["events"], "asks": asks,
                    "ledger_request_id": r.get("ledger_request_id"),
                    "issues": r.get("issues") or []})
    return out


def agencies(model):
    return sorted({r.get("agency_key") for r in _requests(model) if isinstance(r.get("agency_key"), str)})


# ---- rendering ---------------------------------------------------------------------------------------

def _campaign_note(model):
    c = model.get("campaign")
    if c is None or c.campaign_id is None:
        return []
    note = "Campaign: %s (%s)." % (c.display_name, c.campaign_id)
    if c.records_mailbox_label:
        note += " Records mailbox: %s." % c.records_mailbox_label
    return ["<p>%s</p>" % esc(note)]


def _legend(model):
    c = model.get("campaign")
    if c is None or c.law_package == campaign_config.DEFAULT_LAW_PACKAGE:
        return COMPUTED_LEGEND
    return OTHER_LEGEND % c.law_package


def _head(title, model, *, page_style=""):
    notes = ['<p class="diag" role="status">%s</p>' % esc(console_layout.unavailable_note(*console_layout.plain([k]), s.get("code")))
             for k, s in sources(model).items() if s["state"] != "ok"]
    return [console_layout.start(title, "Requests", page_style=page_style),
            "<h1>%s</h1>" % esc(title), "<p>Run %s. %s Nothing is fetched, sent or published.</p>" % (
                esc(model["run_id"]), esc(LABEL))] + _campaign_note(model) + notes


def _documents_href(agency):
    """Screen C accepts only plain ids; tracker keys with spaces or slashes link to its all-agencies page."""
    if type(agency) is str and cd.AGENCY.fullmatch(agency):
        return "/documents?agency=" + urllib.parse.quote(agency, safe="")
    return "/documents"


def _received_cell(r):
    if r["received"] is None:
        return "unavailable"
    if not r["received"]:
        return "0"
    return '<a href="%s">%d files</a>' % (esc(_documents_href(r["agency_key"])), r["received"])


def _ago(days):
    return "no contact recorded" if days is None else ("today" if days == 0 else "%d days ago" % days)


BOARD_STYLE = """
.board-filters{display:flex;flex-wrap:wrap;gap:.35rem;margin:1rem 0}
.board-filters a,.board-filters strong{display:inline-flex;align-items:center;min-height:44px;
 padding:.35rem .7rem;border:1px solid #9aafbd;border-radius:.4rem;margin:0}
.board-filters strong{background:#174b76;color:white}
.board-cards,.board-cards-heading{display:none}
@media(max-width:699px){
 main .board-table{display:none}
 .board-cards-heading{display:block;font-size:1.1rem;margin:.8rem 0 .55rem}
 .board-cards{display:grid;gap:.75rem;list-style:none;margin:0;padding:0}
 .board-cards li{padding:.7rem .85rem;border:1px solid #b7c7d3;border-radius:.6rem;background:#f7fafc}
 .board-cards h3{font-size:1.05rem;margin:0}
 .board-cards dl{display:grid;grid-template-columns:minmax(0,6.5rem) minmax(0,1fr);gap:.15rem .6rem;margin:.25rem 0}
 .board-cards dt{font-weight:600}.board-cards dd{margin:0}
 .board-cards summary{cursor:pointer;color:#174b76;font-weight:600}
}
"""


def _board_cells(row):
    overdue = "; ".join(row["overdue"]) or ("clock unknown" if row["clock_unknown"] else "")
    agency = urllib.parse.quote(row["agency_key"] or "", safe="")
    due = "%s (%s)" % (row["due"], BASIS_WORD.get(row["basis"], "UNKNOWN")) if row["due"] else "unknown"
    return {
        "Agency": '<a href="/agency?agency=%s">%s</a>' % (esc(agency), esc(row["agency"])),
        "Request": esc(row["request_id"]), "Tier 1 (logs / audits)": esc(row["tier1"]),
        "Stage": esc(row["stage"]), "Received": _received_cell(row), "Last contact": esc(_ago(row["last_contact_days"])),
        "Statutory due": esc(due), "Promised": esc(row["promised"] or ""), "Overdue": esc(overdue),
        "Next action": esc(row["next_action"]), "Owner": esc(row["owner"]),
    }


def _board_card(cells):
    primary = ("Request", "Stage", "Next action", "Owner", "Statutory due", "Overdue")
    def fields(keys):
        return "".join('<dt>%s</dt><dd>%s</dd>' % (esc(label), cells[label] or "&mdash;") for label in keys)
    return ('<li><h3>%s</h3><dl>%s</dl><details><summary>Request details</summary><dl>%s</dl></details></li>'
            % (cells["Agency"], fields(primary), fields(k for k in cells if k != "Agency" and k not in primary)))


def render_board(model, today, which="all"):
    out = _head("Requests", model, page_style=BOARD_STYLE)
    missing = console_layout.plain(k for k, s in sources(model).items() if s["state"] != "ok")
    if missing:
        out.insert(1, console_layout.sources_banner(missing))
    if model["timeline"]["state"] != "ok":
        return "\n".join(out + ["<p>No timeline for this run, so no requests can be listed.</p></main></body></html>"]) + "\n"
    rows = board_rows(model, today)
    c = counters(model, rows, today)
    out.append('<p role="status">All requests: %d. Overdue: %d. Drafts pending: %d. Links expiring within %d days: %s.</p>' % (
        c["requests"], c["overdue"], c["drafts_pending"], EXPIRING_DAYS,
        "unavailable" if c["links_expiring_14d"] is None else c["links_expiring_14d"]))
    out.append('<nav class="board-filters" aria-label="Filters">%s</nav>' % " ".join(
        ('<strong aria-current="page">%s</strong>' % esc(t)) if k == which else
        '<a href="/board?filter=%s">%s</a>' % (k, esc(t)) for k, t in FILTERS.items()))
    shown = [_board_cells(r) for r in rows if keep(r, which)]
    if not shown:
        out.append("<p>No requests match this filter.</p>")
    else:
        out.append('<h2 class="board-cards-heading" id="board-card-title">Requests, needs action first</h2>')
        out.append('<ul class="board-cards" aria-labelledby="board-card-title" role="list">')
        out.extend(_board_card(cells) for cells in shown)
        out.append("</ul>")
        out.append('<table class="board-table"><caption>Requests, needs action first</caption><thead><tr>%s</tr></thead><tbody>' % "".join(
            '<th scope="col">%s</th>' % esc(h) for h in shown[0]))
        for cells in shown:
            out.append("<tr>%s</tr>" % "".join("<td>%s</td>" % c for c in cells.values()))
        out.append("</tbody></table>")
    return "\n".join(out + ["</main></body></html>"]) + "\n"


AGENCY_STYLE = """
.agency-links{display:flex;flex-wrap:wrap;column-gap:1.2rem}
.agency-links a{display:inline-flex;align-items:center;font-weight:600}
.requests>details>summary{display:grid;grid-template-columns:1fr auto;align-items:center;gap:.12rem .65rem;
    padding:.85rem 0;list-style:none}
.requests>details>summary::-webkit-details-marker{display:none}
.requests>details>summary::after{content:"+";grid-column:2;grid-row:1/3;font-size:1.4rem;line-height:1}
.requests>details[open]>summary::after{content:"−"}
.requests summary span{grid-column:1;font-size:.92rem;font-weight:500;color:var(--muted)}
.requests summary .overdue{font-weight:650}
.requests>details>section{padding:0 0 1rem}
.requests section details{border-block-start:1px solid var(--line);font-size:.93rem}
.requests section details[open]{padding-bottom:.75rem}
.requests .events{padding:0;list-style:none}
.events li{border-left:3px solid var(--mint);padding-left:.85rem;margin:.85rem 0}
.events li span{display:block}
.requests h3{font-size:1rem;margin:1rem 0 .35rem}
.requests ol,.requests ul{padding-left:1.3rem}
.requests table{font-size:.9rem}
.requests .muted{font-size:.9rem}
.agency-records button{background:var(--paper);color:var(--ink);border:1px solid var(--line)}
.agency-records button:hover{background:var(--mint)}
"""


def agency_title(name, agency):
    """Keep raw tracker keys and digests out of the page heading."""
    name = (name or "").strip()
    if name.casefold().startswith("tracker:"):
        name = name.split(":", 1)[1].strip()
    if (not name or re.search(r"\b[0-9a-fA-F]{12,}\b", name)
            or (name == agency and cd.AGENCY.fullmatch(name))):
        return "Agency requests"
    return name


def _agency_draft(project, source, model, agency):
    """Return one eligible draft, a history destination, or None for an unreadable queue."""
    from . import console_home, console_oversight, console_page_approve
    from .admin_panel import DRAFT_ID

    try:
        state = console_oversight._load_queue(project, source)
        if state["state"] != "ok":
            return None
        queue = state["rows"]
        offices = state.get("mail_offices", {})
        if not isinstance(offices, dict):
            return None
        rows, filed = [], []
        for row in queue:
            # Shared requests can have a resolved office different from the
            # filing agency. An explicitly unconfirmed office matches neither.
            key, _ = offices.get(row["id"], (row["agency_id"], None))
            if key == agency:
                rows.append(row)
            if row["agency_id"] == agency:
                filed.append(row)
        today = datetime.now(ZoneInfo("America/Los_Angeles")).date()
        pending = console_page_approve.pending(
            rows, dict(model, mail_offices=offices, ready_mail=state.get("ready_mail", ())), today)
        if not pending:
            # Draft history filters by the filing agency and rejects a filter
            # absent from the queue. Link to the filtered list only when it
            # shows exactly this office's drafts; otherwise show them all.
            if rows and [r["id"] for r in rows] == [r["id"] for r in filed]:
                return {"history": "/drafts?" + urllib.parse.urlencode({"agency": agency})}
            return {"history": "/drafts"}
        row = pending[0]
        # Approve resolves an id across the whole queue. Never deep-link an
        # ambiguous id, even if only one of its entries is for this agency.
        if not DRAFT_ID.fullmatch(row["id"]) or sum(r["id"] == row["id"] for r in queue) != 1:
            return None
        return {"id": row["id"], "request": row["request_id"],
                "description": console_home.PLAIN_KINDS.get(row["kind"], "A draft needs your review.")}
    except console_page_approve.ERRORS:
        return None


def _agency_next(model, views):
    draft = model.get("agency_draft")
    link = ""
    if draft and "id" in draft:
        label = "Next for you"
        matches = [n for n, view in enumerate(views, 1)
                   if draft.get("request") and draft["request"] in (view["request_id"], view["ledger_request_id"])]
        if len(views) > 1 and len(matches) == 1:
            label += " · Request %d" % matches[0]
        action = draft["description"]
        link = '<a class="task-primary" href="/approve?id=%s">Review draft</a>' % esc(draft["id"])
    elif draft is None:
        label, action = "Draft status unavailable", "Check the approval queue before acting."
        link = '<a class="task-primary" href="/approve">Check approval queue</a>'
    elif any(v["next_action"].get("owner") == "G" for v in views):
        # A timeline may predate a decision, an edit, or a delivery. Never turn
        # an old instruction into a second approval or a prompt to send again.
        label, action = "Next for you", "A draft appears in the timeline. Check its latest status first."
        link = '<a class="task-primary" href="%s">Check draft history</a>' % esc(draft.get("history", "/drafts"))
    else:
        active = [v["next_action"] for v in views if not v["closed"]]
        team = next((a for a in active if a.get("owner") == "coordinator"), None)
        if team:
            label = "Next for the coordinator"
            action = {"draft a cited follow-up for review": "Prepare a follow-up with sources for review.",
                      "resolve missing or conflicting scope, identity or dates": "Check the request, agency and dates.",
                      "establish the clock for this request": "Check when the response is due."}.get(
                          team.get("action"), "Check the request details before following up.")
        elif any(a.get("owner") == "agency" for a in active):
            label, action = "Waiting for the agency", "Check the deadlines below while you wait for a reply."
        elif not active:
            label, action = "Requests closed", "No open requests for this agency."
        else:
            label, action = "Next step", "Check the request details for any outstanding work."
    return '<section class="task"><h2>%s</h2><p>%s</p>%s</section>' % (esc(label), esc(action), link)


def _request_summary(view, number):
    stage = view["stage"]
    due = _day(view["clocks"].get("due"))
    if view["closed"]:
        status = "Closed"
    elif any(m.get("kind") and m["kind"] != "unknown" for m in view["overdue_marks"]):
        status = '<strong class="overdue">Past due on our records</strong>'
    elif view["clocks"].get("state") == "determined":
        status = "Determination recorded"
    elif view["overdue_marks"] or due is None or view["clocks"].get("state") == "unknown":
        status = "Due date unknown"
    else:
        status = "Estimated due date " + esc(due.strftime("%b %d, %Y"))
    title = "Request %d" % number
    if stage in _tl.STAGES:
        title += " · " + stage.replace("follow_up", "follow-up").replace("_", " ").capitalize()
    return '<summary>%s<span>%s</span></summary>' % (esc(title), status)


def render_agency(model, agency):
    views = agency_view(model, agency)
    name = agency_title(next((r["agency"] for r in _requests(model)
                              if r.get("agency_key") == agency and r.get("agency")), None), agency)
    out = [console_layout.start(name, "Agencies", task=True, page_style=AGENCY_STYLE),
           "<h1>%s</h1>" % esc(name), '<p class="purpose">Check requests, deadlines and replies.</p>']
    # A valid tracker slug may not yet be in the documents index. Match the
    # same agency and alias checks as /documents before offering a filter.
    docs_href = _documents_href(agency) if cd._key(model, agency) in cd.agencies(model) else "/documents"
    if model["timeline"]["state"] != "ok":
        out.append('<p class="diag" role="status">The next step is unknown because the timeline could not be loaded.</p>')
    elif not views:
        out.append("<p>No requests for this agency in this run.</p>")
    else:
        out.append(_agency_next(model, views))
    missing = {k: state for k, state in sources(model).items() if state["state"] != "ok"}
    if missing.keys() - {"timeline"}:
        unavailable = console_layout.plain(k for k in missing if k != "timeline")
        out.append('<p class="diag" role="status">We could not load %s. Check the original records before acting.</p>'
                   % esc(", ".join(unavailable)))
    out.append('<nav class="agency-links" aria-label="Related pages"><a href="%s">%s</a>'
               '<a href="/next-steps">Drafts and next steps</a></nav>' % (
                   esc(docs_href), "All documents" if docs_href == "/documents" else "Documents"))
    if views:
        out.append('<section class="task-list requests"><h2>Requests</h2>'
                   '<p class="muted">Open a request to check the dates and sources.</p>')
    for number, v in enumerate(views, 1):
        c = v["clocks"]
        reference = v["request_id"] or v.get("ledger_request_id")
        out.append("<details>" + _request_summary(v, number))
        out.append('<section aria-label="Request %d"><p class="muted">Reference %s</p>' %
                   (number, esc(reference or "unavailable")))
        if v["promised"]:
            out.append('<p>Dates the agency promised to reply</p><p><strong>%s</strong></p>' % esc(", ".join(v["promised"])))
        chain = v["extension_chain"]
        if chain.get("exceeds_14_days"):
            out.append('<p class="overdue"><strong>%s</strong></p>' % esc(chain.get("label") or _tl.EXTENSION_LABEL))
        out.append('<details><summary>How we estimated the dates</summary>'
                   '<p>Check these dates against the original notice before acting.</p>'
                   '<ul><li>Starting point: %s</li><li>Extension date from the notice or register: %s</li>'
                   '<li>Current statutory due date: %s</li></ul>' % (
                       esc(c.get("basis") or "unknown"),
                       esc(", ".join(chain.get("new_dates") or []) or c.get("extended_due") or "none recorded"),
                       esc(c.get("due") or "unknown")))
        for name, key, title in (("determination_due", "base_due", "Determination due"),
                                 ("extension_limit", "extended_due", "Extension limit")):
            basis, source, start = computed_clock(model, {**v, "agency_key": agency}, name, c.get(key))
            out.append("<p>%s: %s (%s; %s). %s.</p>" % (
                title, esc(c.get(key) or "unknown"), basis, esc(start), esc(source)))
        calculated = model.get("deadlines", {}).get((agency, v["request_id"]), {}).get("determination_due", {})
        digest = calculated.get("package", "unavailable").rsplit(" ", 1)[-1][:12]
        out.append("<p>Dates computed from Gov. Code § 7922.535 (law package %s); provisional, not a legal finding.</p>" % esc(digest))
        for m in v["overdue_marks"]:
            if not m.get("kind") or m["kind"] == "unknown":
                out.append('<p class="clock-unknown">Clock unknown: %s</p>' % esc(m.get("label") or "no statutory date is recorded"))
                continue
            out.append('<p class="overdue"><strong>OVERDUE</strong> %s: %s%s</p>' % (
                esc(m.get("kind")), esc(m.get("label")), esc(" (%s, basis %s)" % (m["date"], m.get("basis")) if m.get("date") else "")))
        out.append("</details>")
        out.append("<details><summary>What the last report said</summary>"
                   "<p>This report may predate a decision. Check the current draft before acting.</p>")
        ladder = " &rarr; ".join(("<strong>%s</strong>" % esc(s)) if s == v["stage"] else esc(s) for s in _tl.STAGES)
        out.append("<h3>Stage</h3><p>%s%s</p>" % (ladder, " (closed)" if v["closed"] else ""))
        out.append("<h3>Next action</h3><p>%s: %s</p>" % (esc(v["next_action"].get("owner")), esc(v["next_action"].get("action"))))
        out.append(console_followups.render(model.get("followups"), agency, v["request_id"],
                                             ledger_request_id=v.get("ledger_request_id"), request_number=number))
        out.append("</details>")
        if v["asks"]:
            out.append("<details><summary>What we asked for</summary><ul>%s</ul></details>" % "".join(
                "<li>tier %s %s &mdash; %s: %s</li>" % (esc(a["tier"] or "-"), esc(a["tier_name"] or ""), esc(a["state"]),
                                                       esc((a["text"] or "")[:200])) for a in v["asks"]))
        out.append("<h3>What happened, oldest first</h3>")
        if not v["events"]:
            out.append("<p>None recorded.</p>")
        else:
            out.append('<ol class="events" role="list">')
            for e in v["events"]:
                summary = e.get("summary") or ""
                if e.get("superseded"):
                    summary += " (superseded by a correction)"
                out.append('<li><strong>%s · %s</strong><span>%s</span><span class="muted">Source: %s</span></li>' % (
                    esc(e.get("date") or "undated"), esc(e["type"]), esc(summary), _source(e.get("source") or {}, docs_href)))
            out.append("</ol>")
        if reference:
            query = urllib.parse.urlencode({"agency": agency, "request": reference})
            out.append('<p><a href="/manual-event?%s">Add manual event</a></p>' % esc(query))
        out.append("</section></details>")
    if views:
        out.append("</section>")
    out.append('<div class="task-list agency-records"><h2>Agency records</h2>')
    if "message_links" in model:
        out.append('<details><summary>Check which messages belong to each request</summary>')
        out.extend(_tie_section(model, agency))
        out.append('</details>')
    out.append('<details><summary>Refusals and data retention</summary>')
    out.extend(_agency_sections(model, agency))
    out.append('</details>')
    if "facts_policy" in model:
        out.append('<details><summary>Fact sheets and policy comparison</summary>')
        out.append(_facts_policy_section(model["facts_policy"], agency))
        out.append('</details>')
    out.append('</div>')
    notes = [console_layout.unavailable_note(*console_layout.plain([key]), state.get("code"))
             for key, state in missing.items()]
    out.append(console_layout.run_details('<p>Agency reference %s</p><p>Run %s. %s Nothing is fetched, sent or published.</p><p>%s</p>%s%s' % (
        esc(agency), esc(model["run_id"]), esc(LABEL), esc(_legend(model)), "".join(_campaign_note(model)),
        "".join("<p>%s</p>" % esc(note) for note in notes))))
    return "\n".join(out + ["</main></body></html>"]) + "\n"


def facts_policy(options):
    """Both DF1117L readers over the pinned run; each half fails alone as None (shown 'unknown')."""
    halves = []
    for reader in (_pf.load_facts, _pc.load_comparison):
        try:
            loaded = reader(options["project"], options["run_id"])
            halves.append(loaded["report"] if loaded.get("state") == "ok" else None)
        except Exception:
            halves.append(None)
    return {"facts": halves[0], "comparison": halves[1]}


def _facts_policy_section(summary, agency):
    absent = "not in this run's file"
    facts, comparison = summary["facts"], summary["comparison"]
    if facts is None:
        fact_line = "unknown"
    else:
        sheet = next((a for a in facts["agencies"] if a["agency_id"] == agency), None)
        fact_line = absent if sheet is None else "%d of %d fields have supported statements" % (
            sum(1 for f in sheet["fields"].values() if f["statements"]), len(sheet["fields"]))
    lines = []
    if comparison is None:
        policy_line = "unknown"
    else:
        found = _pc.counts([r for r in comparison["rows"] if r["agency_id"] == agency]).get(agency)
        policy_line = absent if found is None else ", ".join("%s %d" % (k, found[k]) for k in _pc.STATUSES)
        if comparison["input_status"] == "fact_sheets_missing":
            lines.append("<p>%s</p>" % esc(_pc.NO_INPUT))
    link = urllib.parse.quote(agency, safe="")
    return ('<section aria-label="Facts and policy"><h2>Facts and policy</h2><p>Fact sheets: %s</p><p>Policy comparison: %s</p>%s'
            '<p><a href="%s">Fact sheets</a> <a href="%s">Policy comparison</a></p></section>' % (
                esc(fact_line), esc(policy_line), "".join(lines),
                esc("/facts?agency=" + link), esc("/comparison?agency=" + link)))


def tie_links(handler):
    """The current message ties for the agency page: {'state': 'ok', links, token, age} or {'state': 'unavailable', code}.
    ``token`` is None (no control) for a read-only export; ``age`` labels an exported snapshot. Read-only."""
    from . import approval_queue
    source = handler.options["source"]
    try:
        links = source.message_links()
    except (approval_queue.ApprovalQueueError, OSError, ValueError, KeyError, TypeError) as error:
        return {"state": "unavailable", "code": getattr(error, "code", "message_links_unavailable")}
    pin = handler.pin
    return {"state": "ok", "links": links, "token": handler.csrf_token(),
            "age": None if pin is None else "export taken %s" % pin.exported_at}


def _tie_section(model, agency):
    """Each tied message of this agency's requests with "This tie is wrong". Nothing when the model carries no tie data."""
    ties = model.get("message_links")
    if ties is None:
        return []
    out = ["<section><h2>Message ties</h2>"]
    if ties["state"] != "ok":
        code = ties.get("code")
        refresh = " Refresh the export." if code == "message_links_missing" else ""
        out.append('<p class="diag" role="status">Message ties are unavailable (%s).%s No tie can be corrected from here.</p></section>' % (
            esc(code), refresh))
        return out
    ours = {key for r in _requests(model) if r.get("agency_key") == agency for key in (r.get("ledger_request_id"), r.get("request_id"))}
    rows = sorted((sha, link) for sha, link in ties["links"].items() if link["request_id"] in ours)
    if ties["age"]:
        out.append("<p>Current ties as of the %s; the timeline above is not rewritten.</p>" % esc(ties["age"]))
    if not rows:
        out.append("<p>No received message is tied to this agency's requests by an approved link.</p></section>")
        return out
    out.append("<table><caption>Messages tied by an approved link</caption><thead><tr><th scope=\"col\">Message</th>"
               "<th scope=\"col\">Tied to request</th><th scope=\"col\">Correction</th></tr></thead><tbody>")
    for sha, link in rows:
        if ties["token"] is None:
            control = "Read-only: this export cannot take a correction."
        else:
            control = ('<form method="post" action="/message-links/relink"><input type="hidden" name="csrf_token" value="%s">'
                       '<input type="hidden" name="message_sha256" value="%s"><input type="hidden" name="supersedes" value="%s">'
                       '<button type="submit">This tie is wrong</button></form>' % (esc(ties["token"]), esc(sha), esc(link["line_sha256"])))
        out.append("<tr><td>%s</td><td>%s (agency %s)</td><td>%s</td></tr>" % (
            esc(sha[:12]), esc(link["request_id"]), esc(link["agency_id"]), control))
    out.append("</tbody></table><p>A correction only queues a new decision to review; nothing changes until a replacement is "
               "signed and applied, and then only from the next run on.</p></section>")
    return out


def _agency_sections(model, agency):
    out = ["<section><h2>Refusals</h2>"]
    refusals = model.get("refusals", {"state": "unavailable", "code": "not_loaded"})
    rows = [r for r in refusals.get("entries", []) if r["agency_key"] == agency]
    if refusals["state"] != "available":
        out.append("<p>%s</p>" % esc(console_layout.unavailable_note("Refusals", refusals.get("code"))))
    elif not rows:
        out.append("<p>No refusals on our records.</p>")
    else:
        out.append("<table><caption>Refusals</caption><tr><th>Date</th><th>Request</th><th>Item</th>"
                   "<th>What they said</th><th>Their citation (UNVERIFIED by us)</th><th>Reply</th></tr>")
        for r in rows:
            words = r.get("agency_words") or {}
            quote = words.get("quote", "no quote extracted")
            if words.get("page") is not None:
                quote += " (p.%s)" % words["page"]
            reply = {"drafted": "Draft ready", "approved": "Approved", "sent": "Sent",
                     "rejected": "Rejected"}.get(r["reply"], "Not drafted")
            reply = esc(reply)
            if r["reply"] == "drafted" and r.get("queue_id"):
                reply += ' - <a href="/review?id=%s">Review</a>' % esc(urllib.parse.quote(r["queue_id"], safe=""))
            cells = [esc("%s (%s)" % (r.get("date") or "unknown", r["date_basis"])), esc(r["request_id"]),
                     esc("%s: %s" % (r.get("item_no") or "Whole request", r.get("item_text") or "")),
                     esc(quote), esc("; ".join(r["agency_citation"]["text"]) or "None extracted"), reply]
            out.append("<tr>%s</tr>" % "".join("<td>%s</td>" % c for c in cells))
        out.append("</table>")
    out.extend(["<p>%s</p></section>" % esc(READING_LABEL), "<section><h2>Retention</h2>"])
    state = model.get("retention", {"state": "absent"})
    if state.get("state") != "ok":
        out.append("<p>%s</p>" % esc(RETENTION_ABSENT))
        out.append("<p>%s</p></section>" % esc(READING_LABEL))
        return out
    retention, problems = state["rows"], state["problems"]
    selected = agency_retention.summary(retention, agency)
    if problems:
        out.append("<p>Retention source has %d validation problem(s); invalid rows are not shown.</p>" % len(problems))
    if selected:
        out.append("<table><caption>Stated retention</caption><tr><th>System</th><th>Vendor</th><th>Data</th>"
                   "<th>Stated period</th><th>Source</th><th>Confidence</th></tr>")
        for group in selected.values():
            for r in group:
                cells = [r["system"], r["vendor"], r["data_layer"], r["stated_period"],
                         "%s, p.%s, doc %s" % (r["source_kind"], r["page"], r["doc_sha256"][:12]),
                         "%s, %s" % (r["confidence"], r["checked"])]
                out.append("<tr>%s</tr>" % "".join("<td>%s</td>" % esc(c) for c in cells))
        out.append("</table>")
    out.extend("<p>%s</p>" % esc(line) for line in agency_retention.compare(retention, agency))
    out.append("<p>%s</p></section>" % esc(READING_LABEL))
    return out


def _source(src, docs_href):
    kind = src.get("kind")
    if kind == "outbox_receipt" and src.get("message_id"):
        mid = str(src["message_id"])
        return 'message <a href="mid:%s">%s</a>' % (esc(urllib.parse.quote(mid.strip("<>"), safe="@")), esc(mid))
    if kind == "received_item":
        return 'received item <a href="%s">%s</a>' % (esc(docs_href), esc(src.get("item_id")))
    if kind == "manual":
        return "manual entry %s by %s" % (esc(src.get("event_id")), esc(src.get("actor")))
    if kind == "approval_journal":
        return "approval journal %s" % esc(src.get("draft_id"))
    if kind == "register":
        return "tracker row %s" % esc(src.get("request"))
    return esc(json.dumps(src, sort_keys=True))


# ---- panel seam --------------------------------------------------------------------------------------

def serve(handler):
    """Called by admin_panel's GET handler. Returns True when it answered /board or /agency."""
    parts = urllib.parse.urlsplit(handler.path)
    if parts.path not in ("/board", "/agency"):
        return False
    query = urllib.parse.parse_qs(parts.query)
    which = query.get("filter", ["all"])[0]
    agency = query.get("agency", [None])[0]
    # Agency keys are data (tracker names may hold spaces and slashes): bounded here, then matched exactly
    # against the timeline's own agencies below, so an unknown key is a 404 and never reaches a path or query.
    if which not in FILTERS or (parts.path == "/agency" and (
            agency is None or not 0 < len(agency) <= 256 or not agency.isprintable())):
        handler._fail(400)
        return True
    options = handler.options
    try:
        model = load(options["project"], options["run_id"])
    except ValueError:
        handler._fail(503)
        return True
    if parts.path == "/agency" and model["timeline"]["state"] == "ok" and agency not in agencies(model):
        handler._fail(404)
        return True
    today = datetime.now(timezone.utc).date()
    if parts.path == "/agency":
        if model["timeline"]["state"] == "ok":
            model["agency_draft"] = _agency_draft(options["project"], options["source"], model, agency)
        model["message_links"] = tie_links(handler)
        try:  # FLK-REC-8: read-only machine reading from the selected source (pinned export or live), contained on failure
            model["followups"] = options["source"].followup_reading(options["run_id"])
        except Exception:
            model["followups"] = None
        model["facts_policy"] = facts_policy(options)
    handler._send(200, render_board(model, today, which) if parts.path == "/board" else render_agency(model, agency))
    return True
