"""GET /changes: what is new in the selected run since the previous one (DF1117L-14).

Read-only. The comparison is DF1117L-13's outcomes.changes.diff (no second implementation). Hosted: the pinned export against
the newest older installed export under DIR/exports, chosen by install name. Live: the selected run against the previous
settled run-outputs directory. Identities only (ids, codes, 12-hex prefixes); never record text. A section the diff cannot
read says "unavailable", never zero.
"""
import os
import urllib.parse
from datetime import datetime, timezone

from . import approval_queue as aq, console_documents, console_export as ce, console_layout, console_snapshot as snap
from .console_data_age import _pacific
from .outcomes import analysis_ready, changes
from .outcomes.reading import esc

PATHS = ("/changes",)
NAV = ("Changes", 40)
SCAN_CAP = 2000
FIRST = "first export: nothing to compare"
FIRST_LIVE = "first run: nothing to compare"
DIAG = {"history_unavailable": "The installed exports could not be listed safely.",
        "previous_export_invalid": "The nearest older export is not valid, so nothing is compared.",
        "run_not_chronological": "This run's id or install time does not say when it started, so no earlier run can be named.",
        "run_unavailable": "The selected run folder cannot be read.",
        "run_unsettled": "The selected run has not finished writing its outputs yet.",
        "runs_unavailable": "The run folders could not be listed safely.",
        "run_directory_unavailable": "A run folder of the pair cannot be read.",
        "run_order_invalid": "The two runs are not in start order."}


class _Unavailable(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _install(name):
    try:
        return datetime.strptime(name[:16], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _names(root_fd, parts):
    """Entry names of one directory below root_fd (no-follow); more than SCAN_CAP entries is a failure."""
    fd = ce._open_chain(root_fd, parts)
    if fd is None:
        raise _Unavailable("history_unavailable")
    try:
        names = []
        with os.scandir(fd) as scan:
            for entry in scan:
                if len(names) >= SCAN_CAP:
                    raise _Unavailable("history_unavailable")
                names.append((entry.name, entry.is_dir(follow_symlinks=False)))
        return names
    finally:
        os.close(fd)


def _stamp(value):
    try:
        moment = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return "unknown export time"
    return "exported " + _pacific(moment)


def _hosted(handler):
    pin, pinner = handler.pin, handler.server.pinner
    installed, started = _install(pin.name), changes.run_start(pin.run_id)
    if installed is None or started is None:
        raise _Unavailable("run_not_chronological")
    root_fd = None
    try:
        root_fd = aq._open_chain(pinner.root)
        names = _names(root_fd, ["exports"])
    except (OSError, aq.ApprovalQueueError, ce.ExportError):
        raise _Unavailable("history_unavailable") from None
    finally:
        if root_fd is not None:
            os.close(root_fd)
    eligible = []
    for name, _ in names:
        if ce.NAME.fullmatch(name):
            when, begun = _install(name), changes.run_start(name[17:])
            if when is not None and begun is not None and when < installed and begun < started:
                eligible.append((when, name))
    if not eligible:
        return None
    try:
        before = pinner.historical(max(eligible)[1])
    except (snap.SnapshotError, ce.ExportError, aq.ApprovalQueueError, OSError, ValueError, KeyError, TypeError, AttributeError):
        raise _Unavailable("previous_export_invalid") from None
    if before.source_project_id != pin.source_project_id:
        raise _Unavailable("previous_export_invalid")
    sides = tuple((os.path.join(p.path, "run-outputs", p.run_id), p.run_id, _stamp(p.exported_at)) for p in (before, pin))
    return sides


def _settled(root_fd, run):
    fd = ce._open_chain(root_fd, ["run-outputs", run, "outcomes"])
    if fd is None:
        return False
    try:
        raw = snap._read_file(fd, "analysis-ready.json", analysis_ready.MAX_BYTES)
        doc = None if raw is None else aq._strict_load(raw, "invalid")
    finally:
        os.close(fd)
    return type(doc) is dict and doc.get("schema") == analysis_ready.SCHEMA and doc.get("run_id") == run


def _live(handler):
    project, run = handler.options.get("project"), handler.options.get("run_id")
    started = changes.run_start(run)
    if started is None or not project:
        raise _Unavailable("run_not_chronological")
    project, root_fd = os.path.abspath(project), None
    try:
        root_fd = aq._open_chain(project)
        found = {name: changes.run_start(name) for name, is_dir in _names(root_fd, ["run-outputs"])
                 if is_dir and ce.RUN_ID.fullmatch(name)}
        found = {name: begun for name, begun in found.items() if begun is not None}
        if run not in found:
            raise _Unavailable("run_unavailable")
        if (started, run) == max((begun, name) for name, begun in found.items()) and not _settled(root_fd, run):
            raise _Unavailable("run_unsettled")
    except _Unavailable as error:
        raise _Unavailable("runs_unavailable" if error.code == "history_unavailable" else error.code) from None
    except (OSError, snap.SnapshotError, aq.ApprovalQueueError, ce.ExportError):
        raise _Unavailable("runs_unavailable") from None
    finally:
        if root_fd is not None:
            os.close(root_fd)
    older = [(begun, name) for name, begun in found.items() if begun < started]
    if not older:
        return None
    before = max(older)[1]
    return tuple((os.path.join(project, "run-outputs", name), name, "started " + _pacific(found[name]) + "; live run, not exported")
                 for name in (before, run))


def _link(path, agency, text):
    return '<a href="%s?agency=%s">%s</a>' % (path, esc(urllib.parse.quote(agency, safe="")), esc(text))


def _who(path, agency):
    return "unassigned" if agency is None else _link(path, agency, agency) if path else esc(agency)


def _ba(row):
    return " ".join("%s: %s" % (k, "-" if v is None else v) for k, v in row.items())


def _rows(name, kind, row):
    """(html) of one change row in the data's own terms, for the technical box; no links (the plain line links)."""
    agency = row.get("agency_id")
    if name == "facts":
        what = "%s, document %s page %s" % (row["field"], row["document_prefix"], row["page"])
        return "%s: %s" % (_who(None, agency), esc(what))
    if name == "comparison":
        what = "%s%s: %s (%s) now %s (%s)" % (row["field"], "" if row["request_id"] is None else " request " + row["request_id"],
                                              row["before"]["status"], row["before"]["reason"], row["after"]["status"], row["after"]["reason"])
        return "%s: %s" % (_who(None, agency), esc(what))
    if name == "register":
        return "%s: %s" % (_who(None, agency), esc("request %s: %s now %s" % (row["request_id"], _ba(row["before"]), _ba(row["after"]))))
    if name == "received":
        return "%s: %s" % (_who(None, agency), esc("item " + row["item_prefix"]))
    return "%s: %s" % (_who(None, agency), esc("request %s proposal %s" % (row["request_id"], row["proposal_prefix"])))


# ---- plain words for G (AGE-3184) ---------------------------------------------------------------------------
PURPOSE = "What is new since the last records update. A change is something to check, not a finding."
# The order G reads them in: his requests first, then what arrived, then what the records say.
PLAIN_SECTIONS = (("register", "Requests"), ("received", "Documents received"), ("facts", "Statements in the records"),
                  ("comparison", "Policy checks"), ("proposals", "Suggested follow-ups"))
# Every state outcomes/register.py deadline() can write; an unknown code falls back to the dates, then "changed".
CLOCK_WORDS = {"running": "waiting for their answer", "due_today": "answer due today", "past_due_reminder": "past due",
               "determined": "answered", "not_started": "not started yet", "unknown": "due date not known"}
# "gap" stays the word: the comparison means a documented difference from the rule, never a violation.
CHECK_WORDS = {"meets": "matches", "gap": "gap found", "unknown": "not known"}
TECH_KIND = {"added": "New", "changed": "Changed", "removed": "Previous run only"}
DIAG_WORDS = {"history_unavailable": "The earlier records updates could not be listed.",
              "previous_export_invalid": "The previous records update could not be read, so nothing is compared.",
              "run_not_chronological": "We cannot tell when this records update started, so there is nothing to compare "
                                       "it with.",
              "run_unavailable": "This records update could not be read.",
              "run_unsettled": "This records update is still being written. Check again in a few minutes.",
              "runs_unavailable": "The records updates could not be listed.",
              "run_directory_unavailable": "One of the two records updates could not be read.",
              "run_order_invalid": "The two records updates are out of order, so nothing is compared."}
STYLE = """
.changes>details{border-top:1px solid var(--line)}.changes>details>summary{padding:.75rem 0}
.changes ul{padding-left:1.1rem;margin:.25rem 0 .75rem}.changes li{margin:.35rem 0}
.tech{font-size:.9rem;color:var(--muted)}
"""


def _agency(path, agency):
    """The agency as words, linked to this run's page when there is one; a request with no agency says so."""
    if agency is None:
        return "No agency on record"
    name = console_layout.words(agency) or agency
    return _link(path, agency, name) if path else esc(name)


def _day(value):
    try:
        return console_layout.day(datetime.strptime(value, "%Y-%m-%d"))
    except (TypeError, ValueError):
        return None


def _clock(row):
    """One request's change as a sentence: the new standing, else the new due date or answer date."""
    before, after = row["before"], row["after"]
    if before.get("state") != after.get("state") and after.get("state") in CLOCK_WORDS:
        text = "is now %s" % CLOCK_WORDS[after["state"]]
        if before.get("state") in CLOCK_WORDS:
            text += " (was %s)" % CLOCK_WORDS[before["state"]]
        return text
    if before.get("due") != after.get("due"):
        return "has a new answer date: %s" % (_day(after.get("due")) or "not known")
    if before.get("determination_at") != after.get("determination_at") and _day(after.get("determination_at")):
        return "has an answer recorded on %s" % _day(after["determination_at"])
    return "changed"


def _numbers(handler):
    """{agency: {request reference: its number on that agency's page}} for the run this page shows, or None when the
    request list cannot be read (RETURN #2281: a request reads as the Agency page numbers it, never by its code)."""
    project, run = handler.options.get("project"), handler.options.get("run_id")
    return console_documents.agency_page_numbers(project, run, handler.options.get("source")) if project and run else None


def _request(row, numbers):
    """'request 2', the number the agency page gives it; 'a request' when that page does not list it or is unread."""
    number = ((numbers or {}).get(row.get("agency_id")) or {}).get(row.get("request_id"))
    return "request %d" % number if number else "a request"


def _plain(name, kind, row, numbers=None):
    """(html) of one change in plain words; links only go to this run's own pages, never for a removed source.
    A request is named by its agency-page number (numbers: _numbers()); its reference stays in the technical box."""
    agency, linked = row.get("agency_id"), kind != "removed"
    request = "" if row.get("request_id") is None else " for " + _request(row, numbers)
    if name == "register":
        return "%s: %s %s." % (_agency("/agency", agency), esc(_request(row, numbers)), esc(_clock(row)))
    if name == "received":
        return "%s: a new document arrived." % _agency(None, agency)
    if name == "facts":
        what = "about %s on page %s of a document" % (console_layout.words(row["field"]).lower(), row["page"])
        if kind == "removed":
            return "%s: the statement %s is no longer in the records." % (_agency(None, agency), esc(what))
        return "%s: a new statement %s." % (_agency("/facts" if linked else None, agency), esc(what))
    if name == "comparison":
        before, after = (CHECK_WORDS.get(row[side]["status"]) for side in ("before", "after"))
        change = "changed from %s to %s" % (before, after) if before and after and before != after else "has new reasons"
        return "%s: the %s check%s %s." % (_agency("/comparison", agency), esc(console_layout.words(row["field"])),
                                          esc(request), esc(change))
    return "%s: a suggested follow-up%s %s." % (_agency(None, agency), esc(request),
                                               "was added" if kind == "added" else "is gone")


def _items(section):
    """Current-side additions and transitions first, then what only the previous run had."""
    return [(kind, row) for kind in ("added", "changed", "removed") for row in section.get(kind, ())]


def _task(result):
    """The one task box: how many changes, and one button to the first agency whose request changed."""
    counted = [(name, _items(result[name])) for name, _ in PLAIN_SECTIONS if not isinstance(result[name], str)]
    total = sum(len(items) for _, items in counted)
    # A part that could not be compared is not an unchanged part (AGE-3184 self-review).
    partial = len(counted) < len(PLAIN_SECTIONS)
    if not counted:
        return ('<section class="task"><h2>Could not compare</h2><p>We could not compare this update with the last one.'
                '</p></section>')
    if not total:
        return ('<section class="task"><h2>Nothing new</h2><p>%s</p></section>'
                % ("No changes in the parts we could compare. Some parts were not compared." if partial else
                   "No changes since the last records update."))
    first = next((row["agency_id"] for kind, row in _items(result["register"]) if row.get("agency_id") is not None),
                 None) if not isinstance(result["register"], str) else None
    button = "" if first is None else '<a class="task-primary" href="/agency?agency=%s">Open %s</a>' % (
        esc(urllib.parse.quote(first, safe="")), esc(console_layout.words(first) or first))
    return '<section class="task"><h2>Since the last update</h2><p>%d change%s to check.%s</p>%s</section>' % (
        total, "" if total == 1 else "s", " Some parts were not compared." if partial else "", button)


def render_pair(result, sides, numbers=None):
    """The page body for one admitted pair; sides = ((dir, run_id, time text) older, newer); numbers: _numbers()."""
    (_, old_id, old_time), (_, new_id, new_time) = sides
    out = ["<h1>What changed</h1>", '<p class="purpose">%s</p>' % esc(PURPOSE), _task(result)]
    broken = [label for name, label in PLAIN_SECTIONS if isinstance(result[name], str)]
    if broken:
        out.append('<p role="status" class="diag">Not compared this time: %s.</p>' % esc(", ".join(broken)))
    quiet = [label for name, label in PLAIN_SECTIONS if not isinstance(result[name], str) and not _items(result[name])]
    out.append('<section class="task-list changes" aria-label="Changes">')
    for name, label in PLAIN_SECTIONS:
        items = [] if isinstance(result[name], str) else _items(result[name])
        if not items:
            continue
        out.append('<details%s><summary>%s: %d</summary><ul>%s</ul><details class="tech"><summary>Technical details'
                   '</summary><ul>%s</ul></details></details>' % (
                       " open" if name == "register" else "", esc(label), len(items),
                       "".join("<li>%s</li>" % _plain(name, kind, row, numbers) for kind, row in items),
                       "".join("<li>%s %s</li>" % (TECH_KIND[kind], _rows(name, kind, row)) for kind, row in items)))
    if quiet:
        out.append("<p>No changes to: %s.</p>" % esc(", ".join(quiet)))
    out.append("</section>")
    counts = "".join("<li>%s: %s</li>" % (esc(label), esc(result[name]) if isinstance(result[name], str)
                                          else len(result[name][kind])) for name, kind, label in COUNTS)
    out.append(console_layout.run_details(
        "<p>Current run %s (%s). Previous run %s (%s).</p><p>Private; identities only, compared by run id.</p>"
        "<ul>%s</ul>" % (esc(new_id), esc(new_time), esc(old_id), esc(old_time), counts)))
    return "".join(out)


COUNTS = (("facts", "added", "New statements"), ("facts", "removed", "Statements no longer present"),
          ("comparison", "changed", "Comparison rows changed"), ("register", "changed", "Requests changed"),
          ("received", "added", "New received items"), ("proposals", "added", "Gap proposals added"),
          ("proposals", "removed", "Gap proposals removed"))


def _not_compared(sentence, technical):
    """A plain sentence for G; the code and the old wording stay in the technical box."""
    return ('<h1>What changed</h1><p class="purpose">%s</p><section class="task"><h2>Nothing to compare</h2><p>%s</p>'
            '</section><details class="tech"><summary>Technical details</summary><p>%s</p></details>' % (
                esc(PURPOSE), esc(sentence), esc(technical)))


def build(handler):
    """(status, body html) for the page; never raises."""
    try:
        sides = _hosted(handler) if handler.pin is not None else _live(handler)
        if sides is None:
            return 200, _not_compared("This is the first records update, so there is nothing to compare yet.",
                                      (FIRST if handler.pin is not None else FIRST_LIVE) + ".")
        try:
            result = changes.diff(sides[0][0], sides[1][0])
        except changes.ChangesError as error:
            return 200, _not_compared(DIAG_WORDS.get(error.code, "The two records updates could not be compared."),
                                      "Changes: unavailable: %s. %s" % (
                                          error.code, DIAG.get(error.code, "The two runs could not be compared.")))
        return 200, render_pair(result, sides, _numbers(handler))
    except _Unavailable as error:
        return 200, _not_compared(DIAG_WORDS.get(error.code, "The two records updates could not be compared."),
                                  "Changes: unavailable: %s. %s" % (error.code, DIAG.get(error.code, "")))


def serve(handler):
    if handler.path != "/changes":
        return False
    status, body = build(handler)
    if status == 200:
        from . import mail_coverage
        # AGE-3184: a late email already on What happened leaves nothing to do here, so it is a plain line, not a red
        # alert; an email not filed yet, or a failed check, stays red (Home's rule, mail_coverage.needs_you).
        mail = mail_coverage.for_page(handler.options)
        body = mail_coverage.banner(mail, calm=not mail_coverage.needs_you(mail)) + body
    handler._send(status, console_layout.start("What changed", NAV[0], task=True, page_style=STYLE) + body
                  + console_layout.END + "\n")
    return True
