"""GET /timeline[?agency=KEY&month=YYYY-MM&kind=TYPE&page=N]: every agency's events, newest first (DFCON17-07).

Read-only projection of the pinned run's validated ``outcomes/timeline.json``, read through
``console_board.load`` (live or pinned export alike). Filters are checked against what the timeline
holds (unknown, duplicate or extra parameters are 400), applied before paging at 100 rows. Nothing is
fetched, written, sent or published. AGE-3184: the page speaks plain words (what happened, which agency,
when); free text is shown only when a person wrote it, and run ids, date-basis codes and the raw past-due
marks sit in the collapsed run details box.
"""
import math
import re
import urllib.parse
from datetime import datetime
from zoneinfo import ZoneInfo

from . import console_board as cb, console_layout
from .outcomes import timeline as _tl
from .outcomes.reading import esc

PATHS = ("/timeline",)
NAV = None  # the Messages tab links here until it has its own page.
# 25 rows is about two phone screens; 100 made the live page 10.6 screens long at 390 px (AGE-3184 census 12-15).
PAGE_SIZE = 25
PARAMS = ("agency", "month", "kind", "page")
PACIFIC = ZoneInfo("America/Los_Angeles")
_MONTH = re.compile(r"\d{4}-\d{2}")
_PAGE = re.compile(r"[1-9][0-9]{0,5}")
UNAVAILABLE = "Timeline unavailable: no events can be listed, and this is not an empty timeline."
OFFICE_MESSAGE = "A message from them, not about one request"
OFFICE_MESSAGE_MATCHED_ELSEWHERE = ("A message from them that our records file under a different office. "
                                    "Check which is right.")


def _day(value):
    """Pacific calendar day of an aware timestamp; a date-only or naive value keeps its own day (no clock invented)."""
    text = value.strip() if isinstance(value, str) else ""
    if len(text) > 10 and _tl._day(text):
        try:
            stamp = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text)
        except ValueError:
            stamp = None
        if stamp is not None and stamp.tzinfo is not None:
            try:
                return stamp.astimezone(PACIFIC).date()
            except OverflowError:
                return None  # No representable Pacific day for this event.
    return _tl._day(text)


def _basis(event, day):
    """DATED: the day the event is recorded on (an operator-entered promised-date event is dated by its recorded
    day; the promised day stays in new_dates). INFERRED: a promised-date event whose own date is the stated
    deadline (register or received item). COMPUTED: the register's extension limit. UNKNOWN: no date held."""
    if day is None:
        return "UNKNOWN"
    source = (event.get("source") or {}).get("kind")
    if event["type"] == "extension notice" and source == "register":
        return "COMPUTED"
    return "INFERRED" if event["type"] == "promised date" and source != "manual" else "DATED"


def _request_numbers(model):
    """{(agency key, request reference): the request's number on that agency's page} (AGE-3184: a request is named
    by its number there, never by its code). Empty, so no number is shown, when it cannot be worked out."""
    try:
        return {(agency, ref): number for agency in cb.agencies(model)
                for ref, number in cb.request_numbers(cb.agency_view(model, agency)).items()}
    except (KeyError, TypeError, AttributeError, ValueError):
        return {}


def _request_words(numbers, agency_key, request_id):
    """"request 2" by its number on the agency page; "" for an agency's only request (AGE-3184 live census 12-15:
    "request 1" after every agency that has one request; the name already says which); "one of their requests"
    when the number cannot be worked out (no guess)."""
    number = numbers.get((agency_key, request_id)) if request_id else None
    if number and {n for (agency, _), n in numbers.items() if agency == agency_key} == {number}:
        return ""
    return "request %d" % number if number else "one of their requests"


def rows(model):
    """Every event of every request, newest first; undated last; ties by agency, request, kind, input order."""
    out = []
    numbers = _request_numbers(model)
    doc = (model.get("timeline") or {}).get("doc") or {}
    # AGE-3184 census 12-16: a history row named State Parks by its mail office ("California State Parks") while
    # every other row on the page, and the Agencies list, named the same office "California Department of Parks and
    # Recreation (State Parks)". An office that is on the Agencies list goes by that list's name; any other keeps
    # its office name.
    listed = {r.get("agency_key"): r.get("agency") for r in cb._requests(model) if r.get("agency_key") and r.get("agency")}
    for mail in doc.get("agency_mail", {}).get("history", []):
        # AGE-3184 census 12-17: these rows read "Agency correspondence in the office history" (and, for a message
        # matched to another office, "... Check the approved link to a different office."). They are emails from
        # the office kept in its message history, not tied to one request; the row links to that history.
        out.append({"day": _day(mail["date"]), "agency_key": mail["agency_id"],
                    "agency": listed.get(mail["agency_id"]) or mail["agency"],
                    "request": "", "request_words": "", "summary": "", "kind": "received", "superseded": False,
                    "history": True, "notice": False, "basis": "DATED",
                    "what": OFFICE_MESSAGE_MATCHED_ELSEWHERE if mail.get("conflict") else OFFICE_MESSAGE})
    for request in cb._requests(model):
        for event in request["events"]:
            day = _day(event.get("date"))
            out.append({"day": day, "agency_key": request.get("agency_key"),
                        "agency": request.get("agency") or request.get("agency_key") or "unknown",
                        "request": request.get("request_id") or "", "kind": event["type"],
                        "request_words": _request_words(numbers, request.get("agency_key"), request.get("request_id")),
                        "summary": event.get("summary") or "", "superseded": bool(event.get("superseded")),
                        "notice": cb._register_notice(event), "what": cb.event_words(event), "basis": _basis(event, day)})
    order = sorted(range(len(out)), key=lambda i: (out[i]["day"] is None, -(out[i]["day"].toordinal() if out[i]["day"] else 0),
                                                   str(out[i]["agency_key"]), out[i]["request"], out[i]["kind"], i))
    return [out[i] for i in order]


def parse(query, agencies):
    """Validated {'agency','month','kind','page'} from a query string, or None when it must be refused (400).
    A blank filter means no filter; agencies is the timeline's own key list (None: the timeline is unavailable)."""
    try:
        pairs = urllib.parse.parse_qsl(query, keep_blank_values=True, strict_parsing=bool(query), max_num_fields=8)
    except ValueError:
        return None
    names = [name for name, _ in pairs]
    if len(set(names)) != len(names) or not set(names) <= set(PARAMS):
        return None
    got = dict(pairs)
    agency, month, kind, page = (got.get(name) or None for name in PARAMS[:3] + ("page",))
    if "page" in got and not _PAGE.fullmatch(got["page"]):
        return None
    if month is not None and not (_MONTH.fullmatch(month) and 1 <= int(month[5:]) <= 12 and int(month[:4]) >= 1):
        return None
    if kind is not None and kind not in _tl.EVENT_TYPES:
        return None
    if agency is not None and (agencies is None and not (0 < len(agency) <= 256 and agency.isprintable())
                               or agencies is not None and agency not in agencies):
        return None
    return {"agency": agency, "month": month, "kind": kind, "page": int(page or 1)}


def _href(filters, page=None):
    query = {k: v for k, v in filters.items() if k != "page" and v}
    if page and page > 1:
        query["page"] = page
    return "/timeline" + ("?" + urllib.parse.urlencode(query) if query else "")


def _controls(model, filters):
    """The filters, collapsed unless one is in use: most visits only read the newest events."""
    def select(name, label, everything, options):
        return '<label>%s <select name="%s"><option value="">%s</option>%s</select></label>' % (
            esc(label), name, esc(everything), "".join('<option value="%s"%s>%s</option>' % (
                esc(v), " selected" if v == filters[name] else "", esc(t)) for v, t in options))
    names = {r.get("agency_key"): r.get("agency_key") for r in cb._requests(model)}
    names.update({m["agency_id"]: m["agency"] for m in _history(model)})
    # The Agencies list's name wins here too, as on the history rows (AGE-3184).
    names.update({r.get("agency_key"): r.get("agency") for r in cb._requests(model) if r.get("agency")})
    keys = sorted(k for k in names if isinstance(k, str))
    used = any(filters[k] for k in PARAMS[:3])
    return ('<details class="filters"%s><summary>Pick an agency, type or month</summary>'
            '<form method="get" action="/timeline" aria-label="Timeline filters">%s%s<label>Month <input type="month" '
            'name="month" value="%s"></label><button type="submit">Show</button><a href="/timeline">Show everything</a>'
            '</form></details>' % (
                " open" if used else "", select("agency", "Agency", "All agencies", [(k, names[k]) for k in keys]),
                select("kind", "What happened", "Everything", [(k, cb.EVENT_WORDS.get(k, k)) for k in _tl.EVENT_TYPES]),
                esc(filters["month"] or "")))


def _late(r):
    """True when a request is open and one of its dates has passed: the same test as the Agencies 'Past due' list."""
    return not r.get("closed") and any(m.get("kind") != "unknown" for m in r["overdue_marks"])


def _who(r):
    """An agency's display name, as on the Agencies list (no tracker prefix)."""
    return cb._name({"agency": r.get("agency") or "", "agency_key": r.get("agency_key")})


def _scope(model, agency):
    return [r for r in cb._requests(model) if agency is None or r.get("agency_key") == agency]


def _unknown(r):
    """An open request whose answer date we cannot tell: it may be past due, so it is never counted as on time."""
    return not r.get("closed") and not _late(r) and any(m.get("kind") == "unknown" for m in r["overdue_marks"])


def _task(model, agency):
    """The one box: how many open requests are past due, and one button to them (or to the chosen agency). Requests
    with an unknown answer date are said, never counted as not past due."""
    late = [r for r in _scope(model, agency) if _late(r)]
    unknown = sum(1 for r in _scope(model, agency) if _unknown(r))
    unsure = ("" if not unknown else " For %s we do not know when the answer is due."
              % ("1 open request" if unknown == 1 else "%d open requests" % unknown))
    if not late and unknown:
        return ('<section class="task"><h2>Nothing known to be past due</h2><p>No open request is known to be past due.'
                '%s</p></section>' % esc(unsure))
    if not late:
        return '<section class="task"><h2>Nothing past due</h2><p>No open request is past due.</p></section>'
    if agency is not None:
        href, button = "/agency?agency=" + urllib.parse.quote(agency, safe=""), "Open %s" % _who(late[0])
    else:
        href, button = "/board?filter=overdue", "See past-due requests"
    return ('<section class="task"><h2>Past due</h2><p>%s past due on our records.%s</p><a class="task-primary" '
            'href="%s">%s</a></section>' % (
                "1 open request is" if len(late) == 1 else "%d open requests are" % len(late), esc(unsure), esc(href),
                esc(button)))


def _dates_passed(model, agency):
    """Which deadlines passed, one plain sentence per request; collapsed. The 'not a legal finding' caveat stays visible.
    AGE-3184 census 12-16: two of nine lines under "Which deadlines passed" said "We do not know when their answer is
    due."; nothing had passed for those. A request whose only mark is an unknown date is named in its own short list,
    and the title says what the box holds."""
    lines, unknown = [], []
    numbers = _request_numbers(model)
    for r in _scope(model, agency):
        texts = []
        for m in r["overdue_marks"]:
            if m.get("kind") == "unknown":
                text = "We do not know when their answer is due."
            else:
                text = cb.MARK_WORDS.get(m.get("kind"), "A deadline passed on %s.") % cb._date(m.get("date"))
            if text not in texts:
                texts.append(text)
        # AGE-3184 live census 12-15: a request with two passed dates had two lines, the name said twice. Now one
        # line per request names it once and says each date.
        if texts:
            words = _request_words(numbers, r.get("agency_key"), r.get("request_id"))
            name = esc(_who(r) + (", " + words if words else ""))
            if texts == ["We do not know when their answer is due."]:
                unknown.append("<li>%s</li>" % name)
            else:
                lines.append("<li>%s: %s</li>" % (name, esc(" ".join(texts))))
    if not lines and not unknown:
        return ""
    title = ("Which deadlines passed, and which we do not know" if lines and unknown else
             "Which deadlines passed" if lines else "Which answer dates we do not know")
    # The caveat follows the dates it is about; a box with no date shown has none.
    body = ('<ul>%s</ul><p class="muted">These dates are counted from our records. They are not a legal finding.</p>'
            % "".join(lines) if lines else "") + (
        ("<p>We do not know when these answers are due:</p><ul>%s</ul>" if lines else "<ul>%s</ul>") % "".join(unknown)
        if unknown else "")
    return '<details class="passed"><summary>%s</summary>%s</details>' % (title, body)


# How a date was found, when it is not simply the day it happened (DATED). The code stays in data-basis for checks.
# A COMPUTED date (the tracker's extension limit) is explained in the event's own words (_what), under "Notice date
# not known", because the tracker holds no date for their notice.
BASIS_NOTE = {"INFERRED": "This is the date they gave.", "UNKNOWN": ""}


def _when(r):
    """The words for when an event happened: its day, "Notice date not known" or "No date"."""
    return ("<span>Notice date not known</span>" if r.get("notice") else
            '<time datetime="%s">%s</time>' % (r["day"].isoformat(), esc(console_layout.day(r["day"])))
            if r["day"] else "<span>No date</span>")


def _event(r, dated=True):
    """One event: when, what happened, and which agency and request. Its day stays in data-day for order and filters.
    The same event said again on the same day is one row with how many times (r["times"]). dated=False leaves the
    when out, for a row listed under a heading that already says it (_days)."""
    agency = esc(_who({"agency": r["agency"], "agency_key": r["agency_key"]}))
    if isinstance(r["agency_key"], str) and r["agency_key"]:
        page = "/asks" if r.get("history") else "/agency"
        agency = '<a href="%s?agency=%s">%s</a>' % (page, esc(urllib.parse.quote(r["agency_key"], safe="")), agency)
    note = "" if r.get("notice") else BASIS_NOTE.get(r["basis"], "")
    times = r.get("times", 1)
    return ('<li class="event" data-day="%s" data-basis="%s">%s<span class="what">%s</span><span class="who">%s%s'
            '</span>%s</li>' % (
                r["day"].isoformat() if r["day"] else "undated", r["basis"], _when(r) if dated else "",
                esc(r["what"]) + (", %d times" % times if times > 1 else ""), agency,
                " · " + esc(r["request_words"]) if r["request_words"] else "",
                '<span class="muted">%s</span>' % esc(note) if note else ""))


def repeats(chosen):
    """Rows next to each other that would read exactly the same (same day, words, agency and request) become one
    row with "times": the live page listed "Something arrived from them" for one request row after row. Order,
    filters and the event count are unchanged; rows that differ in any shown word stay apart. Only a known day and
    one known request may join: two requests both shown as "one of their requests", or two undated events, stay apart
    because nothing shows they are the same request or the same day."""
    out, last = [], None
    for r in chosen:
        shown = (_event(r), r["agency_key"], r["request"]) if r["day"] and r["request"] else None
        if shown is not None and shown == last:
            out[-1] = dict(out[-1], times=out[-1].get("times", 1) + 1)
        else:
            out.append(r)
        last = shown
    return out


def _days(page_rows):
    """The page's rows under one heading per day, so a day is said once (AGE-3184 live census 12-15: 25 rows each
    said their own date, "Dec 7, 2026" seven times in a row). Rows keep their order; a heading starts whenever the
    when-words change, so a "Notice date not known" row is never shown under a day, and undated rows sit under
    "No date". Each row keeps its day in data-day."""
    groups = []
    for r in page_rows:
        when = _when(r)
        if groups and groups[-1][0] == when:
            groups[-1][1].append(r)
        else:
            groups.append((when, [r]))
    return "".join('<h2 class="day">%s</h2><ol class="events" role="list">%s</ol>' % (
        when, "".join(_event(r, dated=False) for r in group)) for when, group in groups)


def _technical(model, filters):
    """Run, legend and the raw past-due marks, for checking; collapsed in the run details box."""
    marks = []
    for r in _scope(model, filters["agency"]):
        for m in r["overdue_marks"]:
            text = ("clock unknown: " if m.get("kind") == "unknown" else "OVERDUE (COMPUTED, basis %s): " % (
                cb.BASIS_WORD.get(m.get("basis"), "UNKNOWN"))) + (m.get("label") or "")
            marks.append("<li>%s %s: %s</li>" % (esc(r.get("agency") or r.get("agency_key")), esc(r.get("request_id")),
                                                esc(text)))
    return cb.about_dates(model, "<p>Days are counted in Pacific time.</p>", (
        "<p>Basis per event: DATED (the day it happened), INFERRED (a date the agency stated), COMPUTED (an extension "
        "limit), UNKNOWN (no date held).</p>%s" % ("<ul>%s</ul>" % "".join(marks) if marks else "")))


PURPOSE = "Every letter, answer and call with the agencies, newest first."
STYLE = """
.filters,.passed{border:1px solid var(--line);border-radius:1rem;padding:0 1rem;background:var(--card)}
.filters form{display:grid;gap:.6rem;padding-bottom:1rem}.filters label{display:grid;gap:.2rem}
.filters select,.filters input{font:inherit;min-height:44px}
.events{list-style:none;padding:0;margin:0 0 .5rem}.events li{display:grid;gap:.1rem;padding:.7rem 0;
    border-bottom:1px solid var(--line)}
.days h2.day{font-size:1rem;margin:1.2rem 0 0;padding-bottom:.3rem;border-bottom:2px solid var(--line)}
.events .what{font-weight:650}
.pager p{margin:.5rem 0 0}
"""


def render(model, filters, page_rows=(), total=0, lines=None):
    """total counts events; lines (default total) counts the rows they make once repeats are joined, for paging."""
    lines = total if lines is None else lines
    out = [console_layout.start("Timeline", "Timeline", task=True, page_style=STYLE), "<h1>What happened</h1>",
           '<p class="purpose">%s</p>' % esc(PURPOSE)]
    if model["timeline"]["state"] != "ok":
        out.append('<section class="task"><h2>Timeline unavailable</h2><p>We could not load the timeline, so no events '
                   'are shown. This does not mean nothing happened.</p></section>')
        out.append('<details class="tech"><summary>Technical details</summary><p>%s</p></details>' % esc(
            UNAVAILABLE + " " + console_layout.unavailable_note("Timeline", model["timeline"].get("code"))))
        out.append(_technical(model, filters))
        return "\n".join(out + [console_layout.END])
    from .outcomes import mail_views
    out.append(mail_views.unmatched_panel(model["timeline"]["doc"]))
    pages = max(1, math.ceil(lines / PAGE_SIZE))
    out += [_task(model, filters["agency"]), _dates_passed(model, filters["agency"]), _controls(model, filters)]
    if not total:
        out.append("<p>%s</p>" % ("No events match these filters." if any(filters[k] for k in PARAMS[:3])
                                  else "No events are recorded yet."))
        out.append(_technical(model, filters))
        return "\n".join(out + [console_layout.END])
    page = filters["page"]
    destinations = [(page - 1, "Previous page"), (page + 1, "Next page")]
    if page > 2:  # On page 2, Previous page already goes to the first page.
        destinations.insert(0, (1, "First page"))
    links = " ".join('<a href="%s">%s</a>' % (esc(_href(filters, n)), text)
                     for n, text in destinations if 1 <= n <= pages)
    # AGE-3184 census 12-16: the purpose line above already says "newest first"; the count says only how many.
    out.append('<nav class="pager" aria-label="Timeline pagination"><p role="status">%d event%s.%s</p>%s'
               '</nav>' % (total, "" if total == 1 else "s", " Page %d of %d." % (page, pages) if pages > 1 else "",
                           links))
    out.append('<section class="days" aria-label="Events">%s</section>' % _days(page_rows))
    if links:
        out.append('<nav class="pager" aria-label="Pages">%s</nav>' % links)
    out.append(_technical(model, filters))
    return "\n".join(out + [console_layout.END])


def _history(model):
    return (model["timeline"].get("doc") or {}).get("agency_mail", {}).get("history", [])


def serve(handler):
    options = handler.options
    try:
        model = cb.load(options["project"], options["run_id"])
    except ValueError:
        handler._fail(503)
        return True
    ok = model["timeline"]["state"] == "ok"
    agencies = set(cb.agencies(model)) | {m["agency_id"] for m in _history(model)} if ok else None
    filters = parse(urllib.parse.urlsplit(handler.path).query, agencies)
    if filters is None:
        handler._fail(400)
        return True
    chosen = [r for r in rows(model) if not (
        (filters["agency"] and r["agency_key"] != filters["agency"]) or (filters["kind"] and r["kind"] != filters["kind"])
        or (filters["month"] and not (r["day"] and r["day"].isoformat().startswith(filters["month"]))))] if ok else []
    joined = repeats(chosen)
    if filters["page"] > max(1, math.ceil(len(joined) / PAGE_SIZE)):
        handler._fail(400)
        return True
    start = (filters["page"] - 1) * PAGE_SIZE
    handler._send(200, render(model, filters, joined[start:start + PAGE_SIZE], len(chosen), len(joined)))
    return True
