"""Admin console Screens E (project oversight) and F (public updates) (REC-CON-3).

  records panel  ->  GET  /oversight                  Screen E: Now / Stuck / Needs G
                     GET  /public-updates             Screen F: status lines by state, switch, packets awaiting G
                     POST /public-updates/retract     Undo one posted line, or veto one still holding
                     POST /public-updates/off         turn the auto-post switch OFF (any console user)
                     POST /public-updates/kill        kill switch

Read-only views over files that other units own: the timeline (REC-TL-1), the release-link register
(REC-LINK-1), the run reports and the health watch (REC-HEALTH-1), the approval queue (REC-AUTO-4) and the
public-updates journal (REC-PUB-1). Each source fails alone and is named unavailable. The only writes are the
Screen F buttons: retract, OFF and kill only ever make things safer, and /public-updates/approve-line (CON-LINE-APPROVE-1)
records G's pasted signature over one exact line (scope public-update-line-v1; journal mode only journals it). Nothing here
turns the switch ON, advances or posts a line, fetches, sends or publishes. Agencies, requests and
campaign are data. Overdue marks and "stuck" are arithmetic on our records, not a legal finding.
"""
import hmac
import os
import re
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import approval_queue, ask_gate, ask_ledger, draft_templates, pipeline_health, public_packets
from .. import approval
from . import public_updates as pu
from . import console_board as cb
from .outcomes import release_links as _rl
from .outcomes.reading import esc
from . import console_journal, console_layout, console_snapshot

STUCK_HOURS = 72
EXPIRING_DAYS = cb.EXPIRING_DAYS
RUN_WINDOW_HOURS = 24
STATES = ("proposed", "holding", "posted", "retracted")
LABEL = "Private; review required. Stuck and overdue are arithmetic on our records, not a legal finding."
ROUTES = {"/public-updates/retract": ("csrf_token", "id"), "/public-updates/off": ("csrf_token",),
          "/public-updates/kill": ("csrf_token",),
          "/public-updates/approve-line": ("csrf_token", "id", "revision", "signature")}  # CON-LINE-APPROVE-1


def _unavailable(code):
    return {"state": "unavailable", "code": code}


# ---- sources -----------------------------------------------------------------------------------------

def _parse_ts(value):
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _target(run_report_path):
    """The run report lives at <runtime>/<target>/run-report.json (the health watch's layout)."""
    if not run_report_path:
        return None
    path = Path(os.path.abspath(run_report_path))
    return path.parent if path.name == "run-report.json" else None


def _load_runs(target_dir, now):
    """Valid reports finished inside the window (newest first) and the latest valid report."""
    if target_dir is None:
        return _unavailable("run_report_not_configured")
    try:
        reports, _bad = pipeline_health._recent_reports(target_dir, pipeline_health.LIMITS, now=now)
        try:
            latest = pipeline_health._read_json(target_dir / "run-report.json")
        except (ValueError, OSError):
            latest = None
        if latest is not None and pipeline_health._valid_report(latest):
            if pipeline_health._future(latest, now):
                return _unavailable("run_report_future")  # never fall back to an older "latest"
            reports.append(latest)
    except (OSError, ValueError, KeyError, TypeError):
        return _unavailable("runs_unreadable")
    seen, runs = set(), []
    for r in reports:
        finished = _parse_ts(r.get("finished_at"))
        if r["run_id"] in seen or finished is None:
            continue
        seen.add(r["run_id"])
        extract = next((s for s in r["stages"] if s["name"] == "extract"), None)
        runs.append({"run_id": r["run_id"], "finished": finished, "status": r["overall_status"],
                     "trigger": r.get("trigger") or r.get("mode"),
                     "items_in": (extract or {})["counts"]["input"] if extract else None,
                     "items_processed": (extract or {})["counts"]["output"] if extract else None,
                     "preserve_pending": sum(o["count"] for o in (extract or {}).get("outcomes", [])
                                             if o.get("code") == "PRESERVE_PENDING") if extract else None})
    runs.sort(key=lambda x: x["finished"], reverse=True)
    window = [x for x in runs if timedelta(0) <= now - x["finished"] <= timedelta(hours=RUN_WINDOW_HOURS)]
    return {"state": "ok", "runs": window, "latest": runs[0] if runs else None}


def _load_health(project, target_dir, now):
    if target_dir is None:
        return _unavailable("health_not_configured")
    try:
        report = pipeline_health.assess(runtime_dir=str(target_dir.parent), target=target_dir.name, console_daily_poll=True,
                                        records_root=Path(project) / "processing-v1", now=now)
        return {"state": "ok", "line": pipeline_health.status_line(report), "report": report}
    except (pipeline_health.HealthError, OSError, ValueError, KeyError, TypeError):
        return _unavailable("health_unreadable")


def _load_queue(project, source, run_id=None):
    """``run_id``: each letter's office is then named as that run's Agencies list names it (display only)."""
    try:
        rows = source.queue_rows()
        context = ask_ledger.mail_context(source, rows)
        if run_id and context["mail_offices"]:
            from .console_page_facts import letter_offices, list_names
            context["mail_offices"] = letter_offices(context["mail_offices"], list_names(project, run_id))
        return {"state": "ok", "rows": rows, **context}
    except approval_queue.ApprovalQueueError as error:
        return _unavailable(error.code if error.code.startswith("console_model_") else "queue_invalid")
    except OSError:
        return _unavailable("queue_io")


class _Files:
    """The two things the REC-PUB-1 switch check needs from its lock object, without taking the lock."""

    def __init__(self, project):
        self.project = project

    def path(self, name):
        return os.path.join(self.project, name)


def _load_public(project, source=None):
    """Read-only fold of the public-updates journal. A missing journal is an empty one, not an error."""
    if source is not None and source.snapshot:
        return source.public_updates()
    try:
        project = pu._dir(project)
        files = _Files(project)
        raw = pu._read(files.path(pu.JOURNAL), pu.MAX_JOURNAL, b"")
        if raw and not raw.endswith(b"\n"):  # a writer is mid-append: ignore the unfinished tail
            raw = raw[:raw.rfind(b"\n") + 1]
        events = [pu._json(line, "journal_invalid") for line in raw.split(b"\n")[:-1]]
        pu._need(all(isinstance(e, dict) and e.get("schema") == pu.SCHEMA for e in events), "journal_invalid")
        lines, _switch, alerts = pu.fold(events)
        switch = pu._switch_state(files, events)
        rows = sorted(lines.values(), key=lambda r: (r["proposed_at"], r["id"]))
        return {"state": "ok", "lines": [{**r, "revision": pu.line_revision(r)} for r in rows],
                "line_payloads": {r["id"]: pu.line_payload_for_row(project, r).decode("utf-8")
                                  for r in rows if r["state"] in ("proposed", "holding")},
                "switch": switch, "alerts": [{k: a.get(k) for k in ("code", "agency_key", "at")} for a in alerts]}
    except pu.PublicUpdatesError as error:
        return _unavailable(error.code)
    except (OSError, KeyError, TypeError, ValueError):
        return _unavailable("journal_unreadable")


def load(project, run_id, run_report_path=None, now=None, *, source=None):
    now = now or datetime.now(timezone.utc)
    source = source or console_snapshot.LiveSource(project)
    board = cb.load(project, run_id, source)
    target = _target(run_report_path)
    return {"run_id": run_id, "now": now, "timeline": board["timeline"], "links": board["links"], "tiers": board["tiers"],
            "runs": _load_runs(target, now), "health": _load_health(project, target, now),
            "queue": _load_queue(project, source, run_id), "public": _load_public(project, source), "project": project,
            "source": source}


def sources(model):
    keys = ("timeline", "links", "runs", "health", "queue", "public")
    return {k: ({"state": "ok"} if model[k]["state"] == "ok" else dict(model[k])) for k in keys}


# ---- derived rows ------------------------------------------------------------------------------------

def stuck_requests(model):
    """Open requests where the ball is ours and nothing dated has happened for STUCK_HOURS."""
    today = model["now"].date()
    out = []
    names = cb.office_names(cb._requests(model))  # one name per office, as its agency page heading
    for r in cb._requests(model):
        if r.get("closed") or r["next_action"].get("owner") not in cb.OURS:
            continue
        days = [d for d in (cb._day(e.get("date")) for e in cb._live(r)) if d and d <= today]
        if not days:
            continue
        idle = model["now"] - datetime.combine(max(days), datetime.min.time(), tzinfo=timezone.utc)
        if idle > timedelta(hours=STUCK_HOURS):
            out.append({"agency": names.get(r.get("agency_key")) or r.get("agency") or r.get("agency_key"),
                        "agency_key": r.get("agency_key"),
                        "request_id": r.get("request_id"),
                        "stage": r.get("stage"), "idle_days": idle.days, "owner": r["next_action"]["owner"],
                        "action": r["next_action"].get("action")})
    return sorted(out, key=lambda x: (-x["idle_days"], x["agency"] or "", x["request_id"] or ""))


def overdue_requests(model):
    rows = cb.board_rows(model, model["now"].date())
    return [r for r in rows if r["overdue"] and not r["closed"]]


def expiring_links(model):
    out = []
    now = model["now"]
    for link in (model["links"].get("doc") or {}).get("links", []):
        try:
            _, days = _rl.status(link, now, warn_days=EXPIRING_DAYS)
        except (ValueError, KeyError, TypeError):
            continue
        if days is not None and 0 <= days <= EXPIRING_DAYS:
            out.append({"host": link.get("host"), "agencies": link.get("agency_ids") or [],
                        "expiry": (link.get("expiry") or {}).get("date"), "days": days})
    return sorted(out, key=lambda x: (x["days"], x["host"] or ""))


def portal_logins(model):
    """Portals we know links on, by host and platform: a login may be needed there. Nothing is fetched."""
    seen = {}
    for link in (model["links"].get("doc") or {}).get("links", []):
        key = (link.get("host"), link.get("platform"))
        seen.setdefault(key, set()).update(a for a in link.get("agency_ids") or [] if isinstance(a, str))
    return [{"host": h, "platform": p, "agencies": sorted(a)} for (h, p), a in sorted(
        seen.items(), key=lambda kv: (str(kv[0][0]), str(kv[0][1])))]


def pending_approvals(model):
    now = model["now"]
    out = []
    for row in (model["queue"].get("rows") or []):
        if row.get("status") != "pending":
            continue
        if row.get("kind") in ask_gate.MAIL and row["id"] not in model["queue"].get("ready_mail", ()):
            continue
        made = _parse_ts(row.get("created_at"))
        office = model["queue"].get("mail_offices", {}).get(row["id"])
        out.append({"id": row["id"], "kind": row.get("kind"), "agency": office[1] if office else row.get("agency_id"),
                    "request": row.get("request_id"),
                    "age_hours": None if made is None else max(0, int((now - made).total_seconds() // 3600))})
    return sorted(out, key=lambda x: (-(x["age_hours"] if x["age_hours"] is not None else -1), x["id"]))


def approvable_ids(model):
    """The pending letters the Approve page itself opens: ready mail it would show (its /approve?id= is a 404 for
    any other pending item, such as a non-mail item or a letter whose approval is unverified or being applied)."""
    from .console_page_approve import _awaiting
    ready = model["queue"].get("ready_mail", ())
    return {row["id"] for row in (model["queue"].get("rows") or []) if _awaiting(row) and row["id"] in ready}


def g_decisions(model):
    names = cb.office_names(cb._requests(model))  # one name per office, as its agency page heading
    return [{"agency": names.get(r.get("agency_key")) or r.get("agency") or r.get("agency_key"),
             "agency_key": r.get("agency_key"),
             "request_id": r.get("request_id"),
             "action": r["next_action"].get("action")}
            for r in cb._requests(model) if r["next_action"].get("owner") == "G" and not r.get("closed")]


def lines_in(model, state):
    return [r for r in (model["public"].get("lines") or []) if r["state"] == state]


# ---- rendering ---------------------------------------------------------------------------------------

NAV = console_layout.nav()


def _table(caption, headers, rows):
    if not rows:
        return "<p>None.</p>"
    return "<table><caption>%s</caption><thead><tr>%s</tr></thead><tbody>%s</tbody></table>" % (
        esc(caption), "".join('<th scope="col">%s</th>' % esc(h) for h in headers),
        "".join("<tr>%s</tr>" % "".join("<td>%s</td>" % esc(c) for c in row) for row in rows))


def _ago(hours):
    return "unknown" if hours is None else ("%d h" % hours if hours < 48 else "%d days" % (hours // 24))


OVERSIGHT_PURPOSE = "Everything that is late, stuck or waiting for you, across all agencies. Tap a row to see it."
OVERSIGHT_STYLE = """
.lines{padding-left:1.1rem}.lines li{margin:.5rem 0}.fold>summary{font-weight:600;padding:.6rem 0}
.tech{font-size:.9rem;color:var(--muted)}
"""
SOURCE_NAMES = {"runs": "the update history", "health": "system health", "queue": "the approval list"}
RUN_WORDS = {"ok": "worked", "warn": "worked, with warnings", "fail": "failed"}
SWITCH_WORDS = {"OFF": "Automatic posting is off.", "ON": "Automatic posting is on.",
                "KILLED": "Automatic posting is stopped for good."}


def _n(count, one, many):
    return "%d %s" % (count, one if count == 1 else many)


def _waited(hours):
    if hours is None:
        return "waiting time not known"
    if hours < 1:
        return "waiting less than an hour"
    return "waiting %s" % (_n(hours, "hour", "hours") if hours < 48 else _n(hours // 24, "day", "days"))


def _pacific(moment):
    from .console_page_runs import ZONE, when
    return when(moment.astimezone(ZONE))


def _agency_link(key, name, ref=None, numbers=None):
    """The agency's name as a link to its page. An agency with several requests also names which one, by its number
    on the agency page, and the link opens that request (AGE-3184 census 12-16: 'Morro Bay Police Department'
    twice in one list, 131 and 103 days, with nothing to tell the two apart)."""
    shown = name or console_layout.words(key) or "Agency not known"
    if not key:
        return esc(shown)
    number = (numbers or {}).get((key, ref)) if ref else None
    if not number:
        return '<a href="/agency?agency=%s">%s</a>' % (esc(urllib.parse.quote(key, safe="")), esc(shown))
    return '<a href="/agency?%s#request-%d">%s</a>' % (
        esc(urllib.parse.urlencode({"agency": key, "request": ref})), number, esc("%s (request %d)" % (shown, number)))


def _fold(title, count, items, empty, *, opened=False, noun=None, said=False, extra=""):
    """A folded list with its count in the heading; an empty list says so in one sentence.

    With noun=(one, many) the heading reads count first ("6 requests waiting on you"), an empty list is its one
    sentence with no fold and no 0, and said=True drops the count the task box above already gave (AGE-3184 census
    12-16: "2 letters wait for your approval" over "Letters to approve: 2"). A count that is not known keeps the
    title and says so. extra is shown after the list (or after the empty sentence)."""
    body = '<ul class="lines named">%s</ul>' % "".join("<li>%s</li>" % i for i in items) if items else "<p>%s</p>" % esc(empty)
    if noun is None or not isinstance(count, int):
        heading = "%s: %s" % (title, count)
    elif not count:
        return "<p>%s</p>%s" % (esc(empty), extra)
    else:
        heading = title if said else _n(count, *noun)
    return '<details class="fold"%s><summary>%s</summary>%s%s</details>' % (
        " open" if opened and items else "", esc(heading), body, extra)


def _step_once(rows, lead=""):
    """List rows of (plain step, agency link html, plain note) so a step shared by several rows is said once
    (AGE-3184): the step, then one line per agency under it. A step only one row has keeps its own line.
    Groups keep the order of their first row; rows keep their order inside a group."""
    groups = {}
    for step, link, note in rows:
        groups.setdefault(step, []).append((link, note))
    items = []
    for step, members in groups.items():
        if len(members) == 1:  # the old single line: "Agency: note. Next: step" or "Agency: step"
            link, note = members[0]
            items.append("%s: %s%s" % (link, esc(note + " ") if note else "", esc(lead + step)))
        else:
            items.append('%s<ul class="lines named">%s</ul>' % (esc(lead + step), "".join(
                "<li>%s%s</li>" % (link, esc(": " + note) if note else "") for link, note in members)))
    return items


def _late_linked(row, numbers=None):
    """One past-due sentence with the agency's name as its link (AGE-3184 live 12-15: every row said the name twice,
    'X has not answered in time. Open X'). A sentence without the name keeps the old 'Open X' link after it."""
    text, name = esc(cb._late_text(row)), cb._name(row)
    ref = next((r for r in (row.get("request_id"), row.get("ledger_request_id"))
                if r and (row["agency_key"], r) in (numbers or {})), None)
    if name and esc(name) in text:
        return text.replace(esc(name), _agency_link(row["agency_key"], name, ref, numbers), 1)
    return "%s %s" % (text, _agency_link(row["agency_key"], "Open " + name, ref, numbers))


def _expiry(link):
    day = cb._day(link["expiry"])
    shown = "%s %d" % (day.strftime("%b"), day.day) if day else "on a date not known"
    left = "today" if link["days"] == 0 else "in " + _n(link["days"], "day", "days")
    return esc("%s: the download link expires %s, %s." % (_site(link), shown, left))


def _site(link):
    """A download site by its host, then the agencies it is linked to. AGE-3184 census 12-16: the portal list read
    "<records portal site>: no agency recorded" on all 6 rows; a site with no agency is now just its
    host, and the list says once that no agency is linked (_unlinked)."""
    names = ", ".join(console_layout.words(a) for a in link["agencies"])
    host = link["host"] or "Unknown site"
    return "%s (%s)" % (host, names) if names else host


def _unlinked(links):
    """One sentence under a list of sites when some have no agency, or "" when every site has one."""
    bare = sum(1 for link in links if not link["agencies"])
    if not bare:
        return ""
    if bare == len(links):
        return "<p>%s</p>" % esc("No agency is linked to %s yet." % ("this site" if bare == 1 else "these sites"))
    return "<p>%s</p>" % esc("No agency is linked to %d of these sites yet." % bare)


def _oversight_task(approvals, late, waiting, complete):
    if approvals:
        head, button = "%s for your approval" % _n(approvals, "letter waits", "letters wait"), ("Approve letters", "/approve")
    elif late:
        head, button = "%s past due" % _n(late, "request is", "requests are"), ("See past-due requests",
                                                                                 "/board?filter=overdue")
    elif waiting:
        head, button = "%s on you" % _n(waiting, "request waits", "requests wait"), ("See requests waiting on you",
                                                                                     "/board?filter=ours")
    elif complete:
        return '<section class="task"><h2>Nothing needs you</h2><p>Nothing is late or waiting for you.</p></section>'
    else:  # an unread list may hold work: never a heading that reads as all clear
        return ('<section class="task"><h2>Could not check everything</h2><p>Nothing found, but some information '
                'could not be loaded, so this may be incomplete.</p></section>')
    return '<section class="task"><h2>%s</h2><a class="task-primary" href="%s">%s</a></section>' % (
        esc(head), esc(button[1]), esc(button[0]))


def _checks(model):
    """The health checks, and the daily backup where the page read it: System health counts it as a check too."""
    health, backup = model["health"], model.get("backup")
    return (health["report"]["checks"] if health["state"] == "ok" else []) + ([backup] if backup else [])


def _oversight_tech(model, runs, health, latest):
    """The old tables, kept for debugging behind Technical details."""
    out = []
    for key, src in sources(model).items():
        if src["state"] != "ok":
            out.append("<p>%s: unavailable (%s). %s</p>" % (esc(key), esc(src.get("code")), esc(console_layout.reason(src.get("code")))))
    if runs["state"] == "ok":
        out.append(_table("Runs in the last %d hours" % RUN_WINDOW_HOURS, ("Run", "Finished (UTC)", "Trigger", "Status",
                                                                         "Items in", "Items processed"),
                          [(x["run_id"], x["finished"].strftime("%Y-%m-%d %H:%M"), x["trigger"], x["status"],
                            x["items_in"], x["items_processed"]) for x in runs["runs"]]))
    if health["state"] == "ok":
        out.append("<p>%s</p>" % esc(health["line"]))
    bad = "".join("<li>%s: %s (%s)</li>" % (esc(c["check"]), esc(c["reason_code"]), esc(c["state"]))
                  for c in _checks(model) if c["state"] != "ok")
    if bad or health["state"] == "ok":
        out.append("<ul>%s</ul>" % bad)
    out.append("<p>PRESERVE_PENDING documents in the latest run: %s.</p>" % esc(
        "unknown" if not latest or latest["preserve_pending"] is None else latest["preserve_pending"]))
    if model["timeline"]["state"] == "ok":
        out.append(_table("Idle requests", ("Agency", "Request", "Stage", "Days idle", "Owner", "Next action"),
                          [(s["agency"], s["request_id"], s["stage"], s["idle_days"], s["owner"], s["action"])
                           for s in stuck_requests(model)]))
    if model["queue"]["state"] == "ok":
        out.append(_table("Pending approvals", ("Draft", "Kind", "Agency", "Request", "Waiting"),
                          [(p["id"][:12], p["kind"], p["agency"], p["request"], _ago(p["age_hours"]))
                           for p in pending_approvals(model)]))
    return '<details class="tech"><summary>Technical details</summary>%s</details>' % "".join(out)


def render_oversight(model):
    """What needs attention, in plain words (AGE-3184): one task box with the one main button, then folded lists
    whose headings give their counts. Request ids, run ids, stage and reason codes sit under Technical details.
    A source that cannot be read is named and its counts read "not known", never zero."""
    from .console_home import PLAIN_KINDS
    runs, health, queue, pub = model["runs"], model["health"], model["queue"], model["public"]
    timeline_ok, links_ok = model["timeline"]["state"] == "ok", model["links"]["state"] == "ok"
    missing = [SOURCE_NAMES.get(k) or console_layout.plain([k])[0] for k, s in sources(model).items() if s["state"] != "ok"]
    pending = pending_approvals(model) if queue["state"] == "ok" else []
    approvable = approvable_ids(model) if queue["state"] == "ok" else set()
    letters = [p for p in pending if p["id"] in approvable]
    others = len(pending) - len(letters)
    late = overdue_requests(model) if timeline_ok else []
    decisions = g_decisions(model) if timeline_ok else []
    stuck = stuck_requests(model) if timeline_ok else []
    expiring = expiring_links(model) if links_ok else []
    latest = runs.get("latest") if runs["state"] == "ok" else None
    out = [console_layout.start("What needs attention", page_style=OVERSIGHT_STYLE, task=True),
           "<h1>What needs attention</h1>", '<p class="purpose">%s</p>' % esc(OVERSIGHT_PURPOSE),
           console_layout.sources_banner(missing),
           _oversight_task(len(letters), len(late), len(decisions), queue["state"] == "ok" and timeline_ok)]

    def unknown(ok, items, title, empty, why, opened=False, count=None, noun=None, said=False, extra=""):
        if not ok:
            return _fold(title, "not known", [], why)
        return _fold(title, len(items) if count is None else count, items, empty, opened=opened, noun=noun,
                     said=said, extra=extra)

    # The task box names one list's count (the same order as _oversight_task): that list's heading does not repeat it.
    boxed = "letters" if letters else "late" if late else "waiting" if decisions else None
    timeline_why = "Not known: the request timeline could not be read."
    extra = ""
    # AGE-3184 census 12-16: "54 other drafts are also waiting, but not ready to approve here yet." Those 54 were
    # messages to match to a request: not drafts, and never something to approve. They are named as the Draft history
    # names them, with a link to only them; anything else pending keeps the drafts sentence.
    matches = sum(p["kind"] == draft_templates.MESSAGE_LINK for p in pending if p["id"] not in approvable)
    if matches:
        extra += '<p>%s <a href="/drafts?kind=%s&amp;state=pending">See the messages to match</a></p>' % (
            esc("%s to match to a request." % _n(matches, "message", "messages")), draft_templates.MESSAGE_LINK)
    if others - matches:  # pending, but not something the Approve page can open: say so and where to see them
        extra += '<p>%s <a href="/drafts?state=pending">See the drafts not decided</a></p>' % esc(
            "%s also waiting, but not ready to approve here yet." % _n(
                others - matches, "other draft is", "other drafts are"))
    # AGE-3184 census 12-16: each line under "Letters to approve" read "<office>: letter, waiting 4 days." A plain letter
    # says only how long it has waited; any other kind keeps its name ("ask for missing records, waiting 2 days.").
    out.append(unknown(queue["state"] == "ok", ['<a href="/approve?id=%s">%s</a>: %s.' % (
        esc(urllib.parse.quote(p["id"], safe="")), esc(p["agency"] or "Agency not known"),
        esc(_waited(p["age_hours"]) if p["kind"] == approval_queue.CORRESPONDENCE else "%s, %s" % (
            (PLAIN_KINDS.get(p["kind"]) or "a letter").lower(), _waited(p["age_hours"])))) for p in letters],
        "Letters to approve", "No letters wait for your approval.",
        "Not known: the approval list could not be read.", opened=True,
        noun=("letter to approve", "letters to approve"), said=boxed == "letters", extra=extra))
    from .console_calendar import _request_numbers  # imported here: console_calendar imports this module
    numbers = _request_numbers(model)  # {} when the timeline cannot be read; an agency's only request gets none
    out.append(unknown(timeline_ok, _step_once(
        [(cb.plain_step(d["action"], "G"), _agency_link(d["agency_key"], d["agency"], d.get("request_id"), numbers), "")
         for d in decisions]),
                       "Requests waiting on you", "No request waits on you.", timeline_why, count=len(decisions),
                       noun=("request waiting on you", "requests waiting on you"), said=boxed == "waiting"))
    out.append(unknown(timeline_ok, [_late_linked(r, numbers) for r in late],
                       "Past due", "Nothing is past due.", timeline_why,
                       noun=("request past due", "requests past due"), said=boxed == "late"))
    stuck_days = _n(STUCK_HOURS // 24, "day", "days")
    out.append(unknown(timeline_ok, _step_once(
        [(cb.plain_step(s["action"], s["owner"]), _agency_link(s["agency_key"], s["agency"], s.get("request_id"), numbers),
          "nothing new for %s." % _n(s["idle_days"], "day", "days")) for s in stuck], lead="Next: "),
        "Stuck on our side for %s or more" % stuck_days, "Nothing is stuck with us.", timeline_why,
        count=len(stuck), noun=("request stuck on our side for %s or more" % stuck_days,
                                "requests stuck on our side for %s or more" % stuck_days)))
    out.append(unknown(links_ok, [_expiry(x) for x in expiring],
                       "Download links that expire within %d days" % EXPIRING_DAYS, "No download link expires soon.",
                       "Not known: the list of download links could not be read.",
                       noun=("download link expires within %d days" % EXPIRING_DAYS,
                             "download links expire within %d days" % EXPIRING_DAYS), extra=_unlinked(expiring)))
    system = []
    if runs["state"] == "ok":
        recent = runs["runs"]
        system.append(esc("%s in the last %d hours." % (_n(len(recent), "update", "updates"), RUN_WINDOW_HOURS)) + (
            esc(" The newest finished %s and %s." % (_pacific(recent[0]["finished"]),
                                                    RUN_WORDS.get(recent[0]["status"], "ended"))) if recent else ""))
    else:
        system.append(esc("Updates: not known. The update history could not be read."))
    if health["state"] == "ok":
        bad = sum(1 for c in _checks(model) if c["state"] != "ok")
        waiting = health["report"].get("waiting")
        system.append(esc("%s %s a look." % (_n(bad, "check", "checks"), "needs" if bad == 1 else "need") if bad
                          else "All checks are fine.")
                      + ' <a href="/health">See System health</a>')
        if waiting is not None:
            system.append(esc("%s waiting to be read." % _n(waiting, "new arrival", "new arrivals")))
    else:
        backup = " The daily backup needs a look." if any(c["state"] != "ok" for c in _checks(model)) else ""
        system.append(esc("System health: not known." + backup) + ' <a href="/health">See System health</a>')
    held = None if not latest else latest["preserve_pending"]
    system.append(esc("Documents on hold: not known." if held is None else "%s on hold." % _n(held, "document is", "documents are"))
                  + ' <a href="/holds">See documents on hold</a>')
    if pub["state"] == "ok":
        holding = lines_in(model, "holding")
        # AGE-3184 census 12-16: "Automatic posting is off. 0 updates are waiting to post." No zero counts.
        system.append(esc("%s %s" % (SWITCH_WORDS.get(pub["switch"], "Automatic posting: not known."),
                                     "%s waiting to post." % _n(len(holding), "update is", "updates are") if holding
                                     else "No update is waiting to post."))
                      + ' <a href="/public-updates">See public updates</a>')
    else:
        system.append(esc("Public updates: not known.") + ' <a href="/public-updates">See public updates</a>')
    out.append('<details class="fold"><summary>How the system is doing</summary><ul class="lines">%s</ul></details>'
               % "".join("<li>%s</li>" % s for s in system))
    if links_ok:
        logins = portal_logins(model)
        out.append(_fold("Portals with download links (you may need to sign in)", len(logins),
                         [esc(_site(p)) for p in logins],
                         "No download links are on a site you may need to sign in to.",
                         noun=("portal with download links (you may need to sign in)",
                               "portals with download links (you may need to sign in)"), extra=_unlinked(logins)))
    # AGE-3184 census 12-16: this note stood between the page's Technical details and the footer's, so the page
    # showed two "Technical details" folds one after the other. The note comes first; the footer's run and export
    # then join the page's own fold (console_data_age._fold_footer).
    out.append("<p>%s Nothing is fetched, sent or published from this page.</p>" % esc(
        "Past due and stuck are counted from our own records, not a legal finding."))
    out.append(_oversight_tech(model, runs, health, latest))
    return "\n".join(out + [console_layout.END]) + "\n"


def _form(path, token, label, fields=()):
    if token is None:  # a read-only export renders no form
        return ""
    hidden = "".join('<input type="hidden" name="%s" value="%s">' % (esc(k), esc(v)) for k, v in fields)
    return ('<form method="post" action="%s"><input type="hidden" name="csrf_token" value="%s">%s'
            '<button type="submit">%s</button></form>' % (path, esc(token), hidden, esc(label)))


PUBLIC_PURPOSE = ("Short updates about our requests that may be shown on the public website. Check each one. "
                  "You can stop an update before it posts, or take it down after.")
PUBLIC_STYLE = OVERSIGHT_STYLE + """
.line{border-top:1px solid var(--line);padding:.5rem 0 1rem}.says{font-weight:600}
.decide{display:grid;gap:.6rem;margin-top:.6rem}.decide form{display:grid;gap:.4rem}.decide button{width:100%}
.line pre{font-size:.85rem;white-space:pre-wrap;overflow-wrap:anywhere;background:var(--paper);border-radius:.5rem;
    padding:.75rem}
form[action$="/kill"] button{background:var(--card);color:var(--coral);border:2px solid var(--coral)}
"""
# (journal state, anchor, heading, sentence when there is none); the first two stay open, the rest are folded.
PUBLIC_STATES = (("holding", "posting-soon", "Posting soon", "No update is about to post."),
                 ("proposed", "waiting", "Waiting to post", "No update is waiting."),
                 ("posted", "posted", "Posted", "No update has posted."),
                 ("retracted", "stopped", "Stopped or taken down", "No update was stopped or taken down."))
REFUSAL_WORDS = {"cap_day": "Today\u2019s limit of %d updates was reached." % pu.CAP_PER_DAY,
                 "cap_agency_day": "Today\u2019s limit of %d updates for this agency was reached." % pu.CAP_PER_AGENCY_DAY,
                 "text_mismatch": "Its wording did not match an allowed sentence."}
STOPPED_WORDS = {"undo": "Stopped from this console.", "kill": "Stopped by the emergency stop."}


def _saved_note(note):
    """A decision saved on this console but not yet applied, in plain words (the raw note stays in Technical details).
    A records update can defer it with no reason or refuse it, so no result or reason is promised."""
    if not note:
        return ""
    if str(note).startswith("not applied:"):
        return console_layout.not_used(note)
    return "Your choice is saved but not used yet. A later records update may use it or turn it down."


def _at(stamp):
    """A journal time (seconds) as a Pacific time G reads, or "a time not known"."""
    try:
        return _pacific(datetime.fromtimestamp(stamp, timezone.utc))
    except (TypeError, ValueError, OverflowError, OSError):
        return "a time not known"


def _line_when(row, on):
    state = row["state"]
    if state == "holding":
        if on:
            return "Can post after %s." % _at(row.get("hold_until"))
        return ("On hold. It can post after %s only if automatic posting is on, or if you sign it."
                % _at(row.get("hold_until")))
    if state == "posted":
        return "Posted %s." % _at(row.get("posted_at"))
    if state == "retracted":
        return STOPPED_WORDS.get(row.get("retract_reason"), "Stopped.")
    return "Not posted. It posts only if automatic posting is on, or if you sign it."


def _signed(row):
    return bool(row.get("revision")) and row.get("signed_revision") == row["revision"]


def _line(row, number, pub, token):
    """One line: its words, agency and timing, then its one stop button and, when it may still post, the signing form.
    The exact text to sign and the line's codes are folded; a read-only copy shows no form."""
    state, payload = row["state"], (pub.get("line_payloads") or {}).get(row["id"])
    signed = _signed(row)
    out = ['<section class="line" id="line-%d"><p class="says">%s</p><p>%s. %s</p>' % (
        number, esc(row.get("text") or "Text not known."), _agency_link(row.get("agency_key"), None),
        esc(_line_when(row, pub.get("switch") == "ON")))]
    if signed and state in ("proposed", "holding"):
        out.append("<p>%s</p>" % esc("Signed by %s for this exact text. A later records update can post it, even "
                                     "with automatic posting off." % (row.get("signed_by") or "you")))
    if row.get("pending_apply"):
        out.append('<p role="status">%s</p>' % esc(_saved_note(row["pending_apply"])))
    forms = []
    if token is not None and state in ("proposed", "holding", "posted"):
        forms.append(_form("/public-updates/retract", token, "Take it down" if state == "posted" else "Stop this update",
                           (("id", row["id"]),)))
    if payload is not None and state in ("proposed", "holding"):  # before the signature box that refers to it
        forms.append('<details class="tech"><summary>Text to sign</summary><pre>%s</pre></details>' % esc(payload))
    if token is not None and state in ("proposed", "holding") and payload is not None and row.get("revision") \
            and not signed:  # CON-LINE-APPROVE-1: G's signature over the exact text lets this one line post
        forms.append('<form method="post" action="/public-updates/approve-line"><input type="hidden" name="csrf_token" '
                     'value="%s"><input type="hidden" name="id" value="%s"><input type="hidden" name="revision" '
                     'value="%s"><label for="sig-%d">To let it post, sign the words in "Text to sign" above and paste '
                     'your signature here</label><textarea id="sig-%d" name="signature" rows="5" required></textarea>'
                     '<button type="submit">Approve this update</button></form>' % (
                         esc(token), esc(row["id"]), esc(row["revision"]), number, number))
    if forms:
        out.append('<div class="decide">%s</div>' % "".join(forms))
    tech = [("Line", row["id"]), ("Agency", row.get("agency_key")), ("State", state),
            ("Revision", row.get("revision")), ("Stop reason", row.get("retract_reason")),
            ("Saved choice", row.get("pending_apply"))]
    out.append('<details class="tech"><summary>Technical details</summary><dl>%s</dl></details></section>' % "".join(
        "<dt>%s</dt><dd>%s</dd>" % (esc(k), esc(v)) for k, v in tech if v))
    return "".join(out)


def _packets_waiting(model):
    """Update packets still waiting for G's signature, or None when they cannot be read. The packet reader also
    lists packets G already signed (not on the site yet); those, and ones with a decision saved, do not wait for
    him: the live page said "1 update packet waits for your signature" while the packets page said "Nothing to
    sign. You signed 1 update." (AGE-3184 census 12-15). The rule is the packets page's own (console_packets)."""
    from . import console_packets  # console_packets imports this module

    try:
        rows = (model.get("source") or console_snapshot.LiveSource(model["project"])).packets_pending(
            model["now"].timestamp())
    except (public_packets.PacketError, OSError, ValueError, KeyError, TypeError):
        return None
    try:
        return [row for row in rows if console_packets._waiting(row)]
    except (AttributeError, KeyError, TypeError):
        return None  # a row the page cannot read is not known, never "nothing waiting"


def _public_task(pub, soon, waiting, packets, token):
    """soon / waiting: the display numbers of the lines that post at the next chance / still need G."""
    if pub["state"] != "ok":
        head, text, button = ("The public updates could not be read",
                              "This does not mean there are none. Try again after the next records update.", None)
    elif soon:
        head, text, button = ("%s soon" % _n(len(soon), "update posts", "updates post"),
                              "Read each one. Stop any update that is wrong.", ("Read the updates", "#line-%d" % soon[0]))
    elif waiting:
        head, text, button = ("%s to post" % _n(len(waiting), "update waits", "updates wait"),
                              "Read each one. Sign an update to let it post, or stop it.",
                              ("Read the updates", "#line-%d" % waiting[0]))
    elif packets is None:  # RETURN #2336: unread packets never read as nothing waiting
        head, text, button = ("The update packets could not be read",
                              "Some may be waiting for your signature. Check the update packets page.",
                              ("Open update packets", "/packets"))
    elif packets:
        head, text, button = ("%s for your signature" % _n(len(packets), "update packet waits", "update packets wait"),
                              "They are signed on the update packets page.", ("Open update packets", "/packets"))
    else:
        head, text, button = "Nothing needs you", "No update is waiting to post.", None
    if token is None:
        text += " This is a read-only copy. Nothing can be changed here."
    return '<section class="task"><h2>%s</h2><p>%s</p>%s</section>' % (esc(head), esc(text), (
        '<a class="task-primary" href="%s">%s</a>' % (esc(button[1]), esc(button[0])) if button else ""))


def _switch_box(pub, token):
    """Automatic posting: its state in one sentence and the two buttons that only make it safer."""
    out = ['<section class="task-list" id="switch"><h2>Automatic posting</h2><p role="status">%s</p>' % esc(
        SWITCH_WORDS.get(pub["switch"], "Automatic posting: not known.")),
        "<p>Only you can turn it on, and not from this page.</p>"]
    if pub.get("pending_apply"):
        out.append('<p role="status">%s</p>' % esc(_saved_note(pub["pending_apply"])))
    if token is not None and pub["switch"] != "KILLED":
        # Each button only makes things safer; "turn off" is offered only while posting is not already off.
        buttons = [] if pub["switch"] == "OFF" else [_form("/public-updates/off", token, "Turn off automatic posting")]
        buttons.append(_form("/public-updates/kill", token, "Emergency stop: stop all posting and every update not yet "
                                                            "posted"))
        out.append('<div class="decide">%s</div>' % "".join(buttons))
    out.append('<details class="tech"><summary>Technical details</summary><p>Switch: %s.%s</p></details></section>' % (
        esc(pub["switch"]), " Saved choice: %s." % esc(pub["pending_apply"]) if pub.get("pending_apply") else ""))
    return "".join(out)


def render_public(model, token):
    """Public updates in plain words (AGE-3184): one task box, the automatic posting switch, then the lines by state
    with their counts first. Line ids, revisions, the exact text to sign and refusal codes sit in folded boxes.
    Every form posts the same fields to the same routes as before; token None (a read-only copy) renders no form."""
    pub = model["public"]
    out = [console_layout.start("Public updates", page_style=PUBLIC_STYLE, task=True),
           "<h1>Public updates</h1>", '<p class="purpose">%s</p>' % esc(PUBLIC_PURPOSE)]
    packets = _packets_waiting(model)
    ok = pub["state"] == "ok"
    on = ok and pub.get("switch") == "ON"
    groups, soon, waiting, number = [], [], [], 0  # display order: by journal state, then journal order
    for state, anchor, title, empty in PUBLIC_STATES:
        rows = lines_in(model, state) if ok else []
        groups.append((state, anchor, title, empty, number + 1, rows))
        for row in rows:
            number += 1
            if state in ("proposed", "holding"):
                # posts at the next chance: held while automatic posting is on, or signed for this exact text
                (soon if (state == "holding" and on) or _signed(row) else waiting).append(number)
    out.append(console_layout.sources_banner(["public updates"] if not ok else []))
    out.append(_public_task(pub, soon, waiting, packets, token))
    # The box already says "No update is waiting to post." when nothing needs G (census 12-16: an empty "Waiting to
    # post: 0" box below said "No update is waiting." again); with another box heading the empty list stays.
    nothing = ok and not soon and not waiting and packets == []
    if ok:
        for state, anchor, title, empty, first, rows in groups:
            if state == "holding" and not rows:
                continue  # an empty "about to post" box would only push the waiting lines down
            if state == "proposed" and not rows and nothing:
                continue
            if state == "holding" and not on:
                title = "On hold"
            if state == "posted":  # the lines G reads come first; the switch, then the history, after them
                out.append(_switch_box(pub, token))
            inner = "".join(_line(row, first + i, pub, token) for i, row in enumerate(rows)) or "<p>%s</p>" % esc(empty)
            if state in ("holding", "proposed"):
                out.append('<section class="task-list" id="%s"><h2>%s</h2>%s</section>' % (
                    anchor, esc("%s: %d" % (title, len(rows))), inner))
            elif not rows:  # census 12-16: "Posted: 0" and "Stopped or taken down: 0" opened to say so again
                if state == "posted":  # nothing on the site yet is worth one line; nothing stopped is not
                    out.append('<p id="%s">%s</p>' % (anchor, esc(empty)))
            else:  # the count first, in words: "2 updates posted"
                out.append('<details class="fold" id="%s"><summary>%s</summary>%s</details>' % (
                    anchor, esc(_n(len(rows), "update", "updates") + " " + title[0].lower() + title[1:]), inner))
        refused = [r for r in pub["lines"] if r["state"] == "refused"]
        if refused:
            out.append(_fold("Updates that were not allowed", len(refused), ["%s: %s %s" % (
                _agency_link(r.get("agency_key"), None), esc(r.get("text") or ""),
                esc(REFUSAL_WORDS.get(r.get("refusal"), "It was not allowed."))) for r in refused], "",
                noun=("update was not allowed", "updates were not allowed")))
    # The task box speaks for the packets when no update line needs G; then this line would only say it again.
    boxed = ok and not soon and not waiting
    if not boxed and packets is None:
        out.append("<p>%s</p>" % esc("Update packets: not known. They could not be read."))
    elif not boxed and packets:
        out.append('<p>%s <a href="/packets">Open update packets</a></p>' % esc(
            "%s for your signature." % _n(len(packets), "update packet waits", "update packets wait")))
    tech = []
    if not ok:
        tech.append("<p>Public updates journal: unavailable (%s). %s</p>" % (
            esc(pub.get("code")), esc(console_layout.reason(pub.get("code")))))
    if ok and pub["alerts"]:
        tech.append(_table("Oversight alerts", ("Code", "Agency", "When"),
                           [(a["code"], a["agency_key"], a["at"]) for a in pub["alerts"]]))
    if ok and any(r["state"] == "refused" for r in pub["lines"]):
        tech.append(_table("Refused lines", ("Line", "Agency", "Reason"),
                           [(r["id"], r["agency_key"], r.get("refusal")) for r in pub["lines"] if r["state"] == "refused"]))
    if packets:
        tech.append(_table("Pending update packets", ("Packet", "Kind", "Agency", "Waiting"),
                           [(p["id"][:12], p["kind"], p["agency_key"], _ago(p["age_hours"])) for p in packets]))
    if tech:
        out.append('<details class="tech"><summary>Technical details</summary>%s</details>' % "".join(tech))
    # AGE-3184 census 12-16: the box read "Run run_.... Private; review required. Stuck and overdue are arithmetic on our
    # records, not a legal finding." This page shows neither stuck nor past-due requests, so only what G can use stays
    # open; the run and the label stay for checking, folded. The box explains only the buttons the page shows (RETURN
    # #2492: "Approve this update" lets a later records update post that line even with automatic posting off, so the
    # box never says every button only stops updates while that button is there).
    shown = "".join(out)
    buttons = ""
    if 'action="/public-updates/approve-line"' in shown:
        buttons = (" If you approve an update, a later records update can post it, even with automatic posting off."
                   " The other buttons only stop updates or turn automatic posting off.")
    elif "<form" in shown:
        buttons = " The buttons here only stop updates or turn automatic posting off."
    out.append(console_layout.run_details(
        "<p>Nothing is sent or published from this page.%s</p>" % buttons +
        '<details class="tech"><summary>Technical details</summary><p>Run %s. %s</p></details>' % (
            esc(model["run_id"]), esc(LABEL))))
    return "\n".join(out + [console_layout.END]) + "\n"


# ---- panel seams -------------------------------------------------------------------------------------

def _model(handler):
    options = handler.options
    return load(options["project"], options["run_id"], options.get("run_report_path"), source=options.get("source"))


def serve(handler):
    """Called by admin_panel's GET handler. Returns True when it answered /oversight or /public-updates."""
    path = urllib.parse.urlsplit(handler.path)
    if path.path not in ("/oversight", "/public-updates") or path.query:
        return False
    try:
        model = _model(handler)
    except ValueError:
        handler._fail(503)
        return True
    if path.path == "/oversight":
        from .admin_panel import parse_as_of  # both import this module
        from .console_page_health import _backup
        model["backup"] = _backup(handler.server.backup_alerts_dir, parse_as_of(handler.options.get("as_of"))[0])[0]
    handler._send(200, render_oversight(model) if path.path == "/oversight" else render_public(model, handler.csrf_token()))
    return True


def _journal_actor(label):
    """Fit any panel-accepted actor label to the journal's stricter actor syntax.

    The panel allows any printable label up to 80 characters (e.g. "Graham (operator)");
    the journal allows [A-Za-z0-9 ._@-], 64 characters. Disallowed characters become "-"
    so the label stays recognisable and Undo/OFF/kill never fail on the label alone.
    """
    text = re.sub(r"[^A-Za-z0-9 ._@-]", "-", str(label)).strip()
    text = re.sub(r"^[^A-Za-z0-9]+", "", text)[:64]
    return text or "console"


def _post_line_approval(handler, fields):
    """Record one pasted signature for one line. Journal mode only journals it; live mode records the verified approval and
    never advances, posts or touches the switch."""
    ident, revision, signature = fields["id"], fields["revision"], fields["signature"].replace("\r\n", "\n")
    if not re.fullmatch(r"[0-9a-f]{16}", ident) or not re.fullmatch(r"[0-9a-f]{64}", revision):
        handler._fail(400)
        return True
    if not signature.strip() or len(signature) > approval.MAX_SIGNATURE:
        handler._fail(403)
        return True
    if handler.server.decisions_dir is not None:
        if console_journal.line_approval(handler, ident, revision, signature):
            handler._send(303, "", location="/public-updates")
        return True
    try:
        pu.approve_line(handler.server.options["project"], ident, signature, revision=revision)
    except pu.PublicUpdatesError as error:
        handler._fail(403 if error.code == "approval_required" else 409 if error.code in (
            "invalid_transition", "line_unknown", "stale_revision", "killed", "text_mismatch") else 503)
        return True
    except OSError:
        handler._fail(503)
        return True
    handler._send(303, "", location="/public-updates")
    return True


def post(handler):
    """Called by admin_panel's POST handler. Returns True when the path is one of ours (answered either way)."""
    if handler.path not in ROUTES:
        return False
    from . import console_origin
    if not console_origin.request_ok(handler, post=True):
        handler._fail(403)
        return True
    fields = handler._body()
    if isinstance(fields, int):
        handler._fail(fields)
        return True
    if set(fields) != set(ROUTES[handler.path]):
        handler._fail(400)
        return True
    if not hmac.compare_digest(fields["csrf_token"].encode("utf-8"), handler.server.csrf_token.encode("ascii")):
        handler._fail(403)
        return True
    if handler.path == "/public-updates/approve-line":
        return _post_line_approval(handler, fields)
    if handler.server.decisions_dir is not None:  # journal mode: checked against the snapshot, journaled, never written
        if console_journal.oversight(handler, handler.path.rpartition("/")[2], fields.get("id")):
            handler._send(303, "", location="/public-updates")
        return True
    project, actor = handler.server.options["project"], _journal_actor(handler.actor or handler.server.actor)
    try:
        if handler.path == "/public-updates/retract":
            if not re.fullmatch(r"[0-9a-f]{16}", fields["id"]):
                handler._fail(400)
                return True
            pu.retract(project, fields["id"], actor)
        elif handler.path == "/public-updates/off":
            pu.turn_off(project, actor)
        else:
            pu.kill(project, actor)
    except pu.PublicUpdatesError as error:
        handler._fail(409 if error.code in ("invalid_transition", "line_unknown") else 400 if error.code in (
            "actor_invalid", "reason_invalid") else 503)
        return True
    except OSError:
        handler._fail(503)
        return True
    handler._send(303, "", location="/public-updates")
    return True
