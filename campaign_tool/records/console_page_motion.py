"""GET /motion: the Oversight page, every open request on one page (AGE-6489; G picked the pipeline-first layout).

Read-only. Requests, past due and who each one waits on come from the Agencies page's own reader and rows
(``console_board.load``, ``board_rows`` and ``counters``), so the two pages count the same run the same way.
Below the stages: the next 14 days (answer dates and dates agencies gave us), who the requests wait on, the latest
events (``console_page_timeline.rows``) and the to-dos the other pages already hold. A request with no date we can
read says "no dates on record yet"; nothing is estimated here. Nothing is written, fetched, sent or approved.
"""
import re
import urllib.parse
from datetime import datetime, timedelta, timezone

from . import console_board as cb, console_layout, console_page_timeline as events_page
from .outcomes import timeline as _tl
from .outcomes.reading import esc

PATHS = ("/motion",)
NAV = ("Oversight", 5)
DAYS = 14
LATEST = 8
PURPOSE = "Every open request: where it stands, who it waits on and what comes next."
NO_DATES = "no dates on record yet"
# Left to right is how a request moves. Every timeline stage has one column; a stage this page does not know, now or
# later, goes to its own "Stage not known" list, never out of the count.
COLUMNS = (("not_sent", "Not sent"), ("asked", "Asked"), ("acknowledged", "Acknowledged"),
           ("followed_up", "Followed up"), ("answered", "Answered"), ("records", "Records in"))
UNKNOWN = ("unknown", "Stage not known")
STAGE_COLUMN = {"not_started": "asked", "drafted": "asked", "sent": "asked",  # really not sent: cb._unsent, first
                "acknowledged": "acknowledged", "extended": "acknowledged", "determined": "answered",
                "denied": "answered", "no_records": "answered", "produced": "records", "analysed": "records",
                "follow_up_sent": "followed_up"}
WHO = {"agency": "agency", "coordinator": "team", "G": "you"}
WAITS = (("agency", "waiting on agencies"), ("team", "waiting on our team"), ("you", "waiting on you"),
         ("none", "not waiting on anyone"))
CHIP_WAITS = {"agency": "Waiting on the agency.", "team": "Waiting on our team.", "you": "Waiting on you.",
              "none": "Not waiting on anyone."}
GAVE = '<span aria-hidden="true">\u25c6 </span><span class="vh">Date they gave us: </span>'
HELD = "Its draft is on hold, so there is nothing to approve now."
DECIDED = "This draft no longer waits for your decision. Open the agency to see what is next."
_PENDING = re.compile(r"approve, edit or reject the pending (\S+) draft")
STYLE = """
:root{--agency:#e0a030;--team:#3f7fbf;--you:#d4553f;--none:#9aa5a4}
main{max-width:90rem}
.vh{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%);white-space:nowrap}
.kpis{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:.6rem;margin-block:1rem}
main .kpis>*{display:block;padding:.7rem .9rem;border:1px solid var(--line);border-top:4px solid var(--line);
    border-radius:.75rem;background:var(--card);color:var(--ink);text-decoration:none;font-size:.88rem;line-height:1.3}
main .kpis a:hover{background:var(--paper)}
.kpis strong{display:block;font-size:1.7rem;line-height:1.2}.kpis .late strong{color:var(--coral)}
main .kpis .agency{border-top-color:var(--agency)}main .kpis .team{border-top-color:var(--team)}
main .kpis .you{border-top-color:var(--you)}
.panel{border:1px solid var(--line);border-radius:1rem;padding:1rem;background:var(--card);margin-block:1rem;min-width:0}
.panel h2{font-size:1.15rem}.panel h3{font-size:.95rem;margin:.8rem 0 .2rem}
.stages{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:.5rem}
.stage{background:var(--paper);border:1px solid var(--line);border-radius:.6rem;padding:.5rem;min-width:0}
.stage h3{display:flex;justify-content:space-between;gap:.5rem;margin:0 0 .3rem}
.stage h3 span{color:var(--muted)}
.stage ul,.days,.moves,.waits ul{list-style:none;margin:0;padding:0}
main .chip{display:block;margin:.35rem 0;padding:.4rem .5rem;border-left:5px solid var(--none);border-radius:.3rem;
    background:var(--card);font-size:.85rem;font-weight:600;line-height:1.25;text-decoration:none}
main .chip:hover{background:var(--mint)}
main .chip.agency{border-color:var(--agency)}main .chip.team{border-color:var(--team)}
main .chip.you{border-color:var(--you)}
.chip small{display:block;margin-top:.1rem;font-size:.78rem;font-weight:500;color:var(--muted)}
.chip .late{color:var(--coral);font-weight:650}
.key{display:flex;flex-wrap:wrap;gap:.2rem 1rem;font-size:.85rem;color:var(--muted)}
.key i,.waits i{display:inline-block;width:.8em;height:.8em;margin-right:.4em;border-radius:.15em;background:var(--none)}
i.agency{background:var(--agency)}i.team{background:var(--team)}i.you{background:var(--you)}
.pair{display:grid;grid-template-columns:minmax(0,2.2fr) minmax(0,1fr);gap:0 1rem;align-items:start}
.pair>div{min-width:0}
.days{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:.3rem}
.days>li{min-height:4.5rem;padding:.35rem;border:1px solid var(--line);border-radius:.4rem;font-size:.8rem}
.days .today{outline:2px solid var(--you)}.days strong{display:block}
.days ul{list-style:none;margin:0;padding:0}
main .days a{display:block;margin-top:.25rem;padding:.25rem .35rem;border-radius:.25rem;background:#f3ead7;
    line-height:1.25;text-decoration:none}
main .days a.gave{background:#e3eef8}
.waits{display:flex;align-items:center;gap:1rem}.waits svg{flex:none}
.ring circle{fill:none;stroke:var(--none);stroke-width:7}
.ring .agency{stroke:var(--agency)}.ring .team{stroke:var(--team)}.ring .you{stroke:var(--you)}
.moves li{padding:.35rem 0;border-bottom:1px solid var(--line);font-size:.95rem}
.moves time::after{content:" · "}.moves .what{font-weight:650}
.moves .who,.moves .muted{display:block;font-size:.9rem}main .moves a{display:inline;padding-block:.85rem}
.todo ul{padding-left:1.1rem;margin:.2rem 0}main .todo summary{padding-left:1.1em;text-indent:-1.1em}
@media(max-width:699px){
    .kpis{grid-template-columns:repeat(2,minmax(0,1fr))}.stages,.pair,.days{grid-template-columns:minmax(0,1fr)}
    .pair>div{display:contents}#waiting-on{order:1}#latest{order:2}#to-dos{order:3}
    .days>li{min-height:0;padding:.4rem .6rem}.days .empty:not(.today){display:none}
}
"""


def _n(count, one, many):
    return "%d %s" % (count, one if count == 1 else many)


def _date(day, today):
    """"Dec 28", kept on one line; the year only when it is not this year."""
    return console_layout.day(day, year=day.year != today.year).replace(" ", "\u00a0")


def _column(row, request):
    """The one column a request stands in. A follow-up that is written but not sent has not moved the request, so it
    stays where the dated events put it, never under "Followed up"."""
    if cb._unsent(row):
        return "not_sent"
    stage = row["stage"]
    if stage == "follow_up_drafted":
        reached = {_tl.EVENT_STAGE[e["type"]] for e in cb._live(request) if e["type"] in _tl.EVENT_STAGE}
        stage = max(reached, key=_tl.STAGES.index, default="sent")
    return STAGE_COLUMN.get(stage, UNKNOWN[0])


def _gave(request):
    """The dates the agency gave us, as the Calendar reads them: promised dates and extension notices."""
    return sorted({day for e in cb._live(request) if e["type"] in ("promised date", "extension notice")
                   for day in map(cb._day, e.get("new_dates") or []) if day})


def _news(request, today):
    """The newest day something is recorded to have happened; a draft or a date only promised is not news."""
    days = [cb._day(e.get("date")) for e in cb._live(request)
            if e["type"] not in cb.NOT_CONTACT and not cb._register_notice(e)]
    return max((d for d in days if d and d <= today), default=None)


def rows(model, today):
    """The Agencies page's row for every request (closed ones too), each with the extra facts this page shows. One
    request is read at a time, so two requests with the same reference can never swap dates."""
    timeline = model["timeline"]
    names = cb.office_names(cb._requests(model))
    out = []
    for request in cb._requests(model):
        alone = dict(model, timeline=dict(timeline, doc=dict(timeline["doc"], requests=[request])))
        row, = cb.board_rows(alone, today)
        clocks = request.get("clocks") or {}
        answered = clocks.get("state") == "determined"
        row.update(agency=names.get(row["agency_key"]) or row["agency"], column=_column(row, request),
                   who=WHO.get(row["owner"], "none"), gave=_gave(request), answered=answered, news=_news(request, today),
                   due_day=None if answered else cb._day(row["due"]))
        out.append(row)
    return out


def dates_words(row, today):
    """(words, late) for a chip's second line: only dates our records hold."""
    parts, late = [], ""
    if row["sent"]:
        parts.append("sent " + _date(row["sent"], today))
    if row["overdue"]:
        late = "past due since " + _date(row["late_since"], today) if row["late_since"] else "past due"
    elif row["due_day"] and row["due_day"] >= today:
        parts.append("answer due " + _date(row["due_day"], today))
    if row["gave"] and row["gave"][-1] >= today:
        parts.append("they gave " + _date(row["gave"][-1], today))
    if not parts and not late:  # nothing ahead: the newest date we do hold, before saying there is none
        due = cb._day(row["due"])
        if row["news"]:
            parts.append("last news " + _date(row["news"], today))
        elif row["gave"]:
            parts.append("they gave " + _date(row["gave"][-1], today))
        elif due:
            parts.append("answer was due " + _date(due, today) if due < today else "answer due " + _date(due, today))
    return " · ".join(parts) or ("" if late else NO_DATES), late


def _number(row, numbers):
    return numbers.get((row["agency_key"], row["request_id"])) or numbers.get((row["agency_key"], row["ledger_request_id"]))


def _label(row, numbers):
    number = _number(row, numbers)
    return cb._name(row) + ("\u00a0· request\u00a0%d" % number if number else "")  # the number never wraps alone


def _href(row, numbers):
    """The agency's page, opened at this request when it is one of several."""
    number, reference = _number(row, numbers), row["request_id"] or row["ledger_request_id"]
    if not row["agency_key"]:
        return "/board"
    if not number:
        return cb._agency_href(row)
    return "%s&request=%s#request-%d" % (cb._agency_href(row), urllib.parse.quote(reference, safe=""), number)


def _chip(row, numbers, today, step):
    words, late = dates_words(row, today)
    line = ('<span class="late">%s</span>' % esc(late) if late else "") + (" · " if late and words else "") + esc(words)
    return ('<li><a class="chip %s" href="%s" title="%s">%s%s<small>%s</small><span class="vh">%s</span></a></li>' % (
        row["who"], esc(_href(row, numbers)), esc("Next: " + step),
        '<span aria-hidden="true">\u26a0\ufe0e </span>' if row["overdue"] else "", esc(_label(row, numbers)), line,
        esc(CHIP_WAITS[row["who"]])))


def _late_first(row):
    """Longest past due first, by the Agencies page's rule; then what waits on G, the team and the agency."""
    return (not row["overdue"], row["late_since"] is None, row["late_since"] or datetime.max.date(),
            ("you", "team", "agency", "none").index(row["who"]), cb._name(row).casefold())


def _stages(open_rows, numbers, today, steps):
    out = ['<section class="panel" id="stages"><h2>Where every request stands</h2><p class="key">'
           '<span><i class="agency"></i>waiting on the agency</span><span><i class="team"></i>waiting on our team</span>'
           '<span><i class="you"></i>waiting on you</span><span>\u26a0\ufe0e past due on our records</span></p>'
           '<div class="stages">']
    columns = COLUMNS + ((UNKNOWN,) if any(r["column"] == UNKNOWN[0] for r in open_rows) else ())
    for key, title in columns:
        here = sorted((r for r in open_rows if r["column"] == key), key=_late_first)
        out.append('<section class="stage" id="stage-%s"><h3>%s <span>%d</span></h3>%s</section>' % (
            key.replace("_", "-"), esc(title), len(here),
            "<ul>%s</ul>" % "".join(_chip(r, numbers, today, steps[id(r)]) for r in here) if here else ""))
    return "".join(out + ["</div></section>"])


def _calendar(open_rows, numbers, today):
    days = {today + timedelta(days=n): [] for n in range(DAYS)}
    estimates = shown = 0
    for row in sorted(open_rows, key=lambda r: cb._name(r).casefold()):
        if row["due_day"] in days:
            days[row["due_day"]].append((row, "", "Due: "))
            shown += 1
            estimates += row["basis"] == "submission_proxy"
        for day in row["gave"]:
            if day in days:
                days[day].append((row, ' class="gave"', GAVE))
    out = ['<section class="panel" id="next-days"><h2>Next %d days</h2><p class="key"><span>Due: their answer is due'
           '</span><span>\u25c6 a date they gave us</span></p>' % DAYS]
    if not any(days.values()):
        out.append("<p>No answer is due and no agency gave a date in the next %d days.</p>" % DAYS)
    out.append('<ol class="days" role="list">')
    for day, entries in days.items():
        classes = " ".join((["today"] if day == today else []) + ([] if entries else ["empty"]))
        out.append('<li%s><strong>%s</strong>%s</li>' % (
            ' class="%s"' % classes if classes else "",
            esc("%s, %s%s" % (day.strftime("%a"), _date(day, today), " (today)" if day == today else "")),
            "<ul>%s</ul>" % "".join('<li><a%s href="%s">%s%s</a></li>' % (
                kind, esc(_href(row, numbers)), what, esc(_label(row, numbers))) for row, kind, what in entries)
            if entries else ""))
    out.append("</ol>")
    if estimates:
        out.append('<p class="muted">%s, counted from the request date on our list.</p>' % (
            "Every answer date above is an estimate" if estimates == shown else "%d of the %d answer dates above %s" % (
                estimates, shown, "is an estimate" if estimates == 1 else "are estimates")))
    undated = sum(not r["due_day"] and not r["answered"] and r["column"] != "not_sent" for r in open_rows)
    if undated:
        out.append("<p>We do not know when the answer is due for %s.</p>" % _n(undated, "open request", "open requests"))
    return "".join(out + ['<p><a href="/calendar">Open the calendar</a></p></section>'])


def _ring(waits, total):
    """The split as a ring (decoration) and as words beside it (the fact)."""
    at, arcs = 0.0, []
    for key, _ in WAITS:
        if waits[key]:
            share = 100.0 * waits[key] / total
            arcs.append('<circle class="%s" cx="21" cy="21" r="16" pathLength="100" stroke-dasharray="%.3f %.3f" '
                        'stroke-dashoffset="%.3f"/>' % (key, share, 100 - share, -at))
            at += share
    return ('<section class="panel" id="waiting-on"><h2>Who it is waiting on</h2><div class="waits"><svg class="ring" '
            'aria-hidden="true" width="110" height="110" viewBox="0 0 42 42"><g transform="rotate(-90 21 21)">%s</g></svg>'
            '<ul>%s</ul></div></section>' % ("".join(arcs), "".join(
                '<li><i class="%s"></i>%d %s</li>' % (key, waits[key], esc(words))
                for key, words in WAITS if waits[key] or key != "none")))


def latest(model, today):
    """The newest things that happened: dated, not in the future, not replaced by a correction, not our own drafts,
    and never a date somebody only promised."""
    return events_page.repeats([
        r for r in events_page.rows(model) if r["basis"] == "DATED" and r["day"] <= today and not r["superseded"]
        and r["kind"] not in ("draft", "hand note")])[:LATEST]


def _movement(model, today):
    found = latest(model, today)
    return ('<section class="panel" id="latest"><h2>Latest movement</h2>%s<p><a href="/timeline">See everything that '
            'happened</a></p></section>' % (
                '<ol class="moves" role="list">%s</ol>' % "".join(events_page._event(r) for r in found)
                if found else "<p>Nothing recorded yet.</p>"))


def _step(row, queue, approvable):
    """The next step in the Agencies page's words. The draft list is newer than the records update that wrote the step,
    so a step asking G to decide on a draft says so when that draft is decided, or on hold and not on Approve. A draft
    the list does not hold proves nothing, so the step stays."""
    from .console_page_approve import MAIL_KINDS, RECORDED  # RECORDED: G's approval is saved, as Approve reads it
    step = cb.plain_step(row["next_action"], row["owner"])
    asked = _PENDING.fullmatch(row["next_action"] or "")
    if not asked or row["owner"] != "G" or queue["state"] != "ok":
        return step
    drafts = [q for q in queue["rows"] if q["kind"] == asked.group(1) and q["agency_id"] == row["agency_key"]
              and q["request_id"] in (row["request_id"], row["ledger_request_id"], _tl.AGENCY_WIDE)]
    waiting = [q for q in drafts if q["status"] == "pending" and q.get("pending_apply") not in RECORDED]
    if drafts and not waiting:
        return DECIDED
    held = waiting and asked.group(1) in MAIL_KINDS and not any(q["id"] in approvable for q in waiting)
    return HELD if held else step


def _todos(open_rows, numbers, steps, queue, letters):
    from . import console_oversight as co  # it builds the menu at import, which loads this page
    mine = []
    if queue["state"] != "ok":
        mine.append("Letters to approve: not known. The list of drafts could not be read.")
    elif letters:
        mine.append('<a href="/approve">%s to approve</a>' % _n(letters, "letter", "letters"))

    def link(row):
        return '<a href="%s">%s</a>' % (esc(_href(row, numbers)), esc(_label(row, numbers)))

    ordered = sorted(open_rows, key=_late_first)
    mine += co._step_once([(steps[id(r)], link(r), "") for r in ordered if r["who"] == "you"])
    team = {}
    for row in ordered:
        if row["who"] == "team":
            team.setdefault(steps[id(row)], []).append(link(row))
    return ('<section class="panel todo" id="to-dos"><h2>To-dos</h2><h3>You</h3>%s<h3>Our team</h3>%s'
            '<p class="muted">Each step is from the last records update.</p>'
            '<p><a href="/approve">Approve</a> <a href="/next-steps">Next steps</a></p></section>' % (
                '<ul class="named">%s</ul>' % "".join("<li>%s</li>" % item for item in mine) if mine
                else "<p>Nothing needs you.</p>",
                "".join('<details><summary>%s (%d)</summary><ul class="named">%s</ul></details>' % (
                    esc(step), len(links), "".join("<li>%s</li>" % item for item in links)) for step, links in team.items())
                or "<p>Nothing for the team.</p>"))


def _kpis(model, all_rows, open_rows, waits, numbers, today):
    offices = len({r["agency_key"] for r in open_rows})
    due = sorted((r for r in open_rows if r["due_day"] and r["due_day"] >= today),
                 key=lambda r: (r["due_day"], cb._name(r).casefold()))
    same = sum(r["due_day"] == due[0]["due_day"] for r in due) - 1 if due else 0
    cards = [("", "/board", len(open_rows), "open request%s · %s" % (
                 "" if len(open_rows) == 1 else "s", _n(offices, "agency", "agencies"))),
             ("late", "/board?filter=overdue", cb.counters(model, all_rows, today)["overdue"], "past due"),
             ("agency", "/board?filter=waiting", waits["agency"], "waiting on agencies"),
             # The Agencies page lists these two together, so each goes to its own list below.
             ("team", "#to-dos", waits["team"], "waiting on our team"),
             ("you", "#to-dos", waits["you"], "waiting on you")]
    out = ['<a class="%s" href="%s"><strong>%d</strong>%s</a>' % (kind, href, count, esc(words))
           for kind, href, count, words in cards]
    out.append('<a href="%s"><strong>%s</strong>next answer due · %s</a>' % (
        esc(_href(due[0], numbers)), esc(_date(due[0]["due_day"], today)),
        esc(_label(due[0], numbers) + (" and %d more" % same if same else ""))) if due else
        "<div><strong>None</strong>no answer date ahead on our records</div>")
    return '<div class="kpis">%s</div>' % "".join(out)


def render(model, today, queue):
    out = [console_layout.start(NAV[0], NAV[0], task=True, page_style=STYLE), "<h1>Oversight</h1>",
           '<p class="purpose">%s</p>' % esc(PURPOSE)]
    timeline = model["timeline"]
    if timeline["state"] != "ok":
        out.append('<p class="diag" role="status">We could not load the request list, so no requests are shown. This '
                   'does not mean there are none.</p>')
        out.append(cb.about_dates(model, "<p>%s</p>" % esc(console_layout.unavailable_note(
            "The request list", timeline.get("code")))))
        return "\n".join(out + [console_layout.END]) + "\n"
    # These build the menu when imported, and the menu loads this page.
    from .console_calendar import _request_numbers
    from .console_oversight import approvable_ids
    numbers = _request_numbers(model)
    all_rows = rows(model, today)
    open_rows = [r for r in all_rows if not r["closed"]]
    waits = {key: sum(r["who"] == key for r in open_rows) for key, _ in WAITS}
    approvable = approvable_ids({"queue": queue}) if queue["state"] == "ok" else set()
    steps = {id(r): _step(r, queue, approvable) for r in open_rows}
    closed = len(all_rows) - len(open_rows)
    if open_rows:
        out += [_kpis(model, all_rows, open_rows, waits, numbers, today), _stages(open_rows, numbers, today, steps)]
    else:
        out.append("<p>%s</p>" % ("Every request is closed." if closed else "No requests are recorded."))
    if closed:
        out.append('<p>%s not shown. <a href="/board?filter=closed">See closed requests</a></p>' % (
            _n(closed, "closed request is", "closed requests are")))
    out += ['<div class="pair"><div>', _calendar(open_rows, numbers, today) if open_rows else "",
            _movement(model, today), "</div><div>", _ring(waits, len(open_rows)) if open_rows else "",
            _todos(open_rows, numbers, steps, queue, len(approvable)), "</div></div>",
            cb.about_dates(model, "<p>Days are counted in Pacific time.</p>")]
    return "\n".join(out + [console_layout.END]) + "\n"


def serve(handler):
    if handler.path != PATHS[0]:  # the page takes no filter: an unexpected query is a 404, as on What changed
        return False
    from . import console_oversight as co
    options = handler.options
    try:
        model = cb.load(options["project"], options["run_id"])
    except ValueError:
        handler._fail(503)
        return True
    today = datetime.now(timezone.utc).astimezone(events_page.PACIFIC).date()
    handler._send(200, render(model, today, co._load_queue(options["project"], options["source"], options["run_id"])))
    return True
