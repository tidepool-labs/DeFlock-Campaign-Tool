"""Console Home section 'Where each agency stands': one read-only row per agency (CON-HOME-2).

Folds the run's timeline requests by agency. An optional hand-staged ``<project>/agency-roster.tsv``
(header ``agency_key<TAB>agency``, public names only) adds agencies with no request in this run. Overdue is
arithmetic on our records, never a legal finding. Nothing here fetches, sends, approves or publishes.
"""
import os
import stat
import urllib.parse
from pathlib import Path

from . import console_board as cb, console_layout
from .outcomes import timeline as _tl
from .outcomes.reading import esc

ROSTER = "agency-roster.tsv"
MAX_ROWS, MAX_FIELD, MAX_BYTES = 200, 120, 64 * 1024
NOTE = "on our records; not a legal finding"
RANK = {"overdue": 0, "ours": 1, "waiting": 2, "closed": 3, "empty": 4}


def _invalid(code):
    return {"state": "unavailable", "code": code}


def load_roster(project):
    """{'state': 'absent'} | {'state': 'ok', 'rows': [(key, name)]} | {'state': 'unavailable', 'code': 'roster_invalid'}."""
    path = Path(project) / ROSTER
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
            return _invalid("roster_invalid")
        text = path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return {"state": "absent"}
    except (OSError, UnicodeDecodeError):
        return _invalid("roster_invalid")
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    if not lines or lines[0].rstrip("\r") != "agency_key\tagency" or len(lines) - 1 > MAX_ROWS:
        return _invalid("roster_invalid")
    rows, seen = [], set()
    for line in lines[1:]:
        parts = line.rstrip("\r").split("\t")
        if len(parts) != 2 or not all(0 < len(p) <= MAX_FIELD and p.isprintable() for p in parts) or parts[0] in seen:
            return _invalid("roster_invalid")
        seen.add(parts[0])
        rows.append(tuple(parts))
    return {"state": "ok", "rows": rows}


def _basis(mark):
    if mark.get("kind") == "promised_date_passed" or mark.get("basis") == "recorded_receipt":
        return "DATED"
    return "INFERRED" if mark.get("basis") == "submission_proxy" else "UNKNOWN"


def _contact(row, today):
    days = [cb._day(e.get("date")) for e in cb._live(row)
            if (e.get("source") or {}).get("kind") in cb.CONTACT_SOURCES and e.get("type") not in cb.NOT_CONTACT]
    days = [d for d in days if d and d <= today]
    return max(days) if days else None


def _urgent(model, row):
    marks = [m for m in row["overdue_marks"] if m.get("kind") != "unknown"]
    return (not marks, row["next_action"].get("owner") not in cb.OURS, (row.get("clocks") or {}).get("due") or "9999")


def _fold(model, today, agency, requests):
    opened = [r for r in requests if not r.get("closed")]
    contact = [d for d in (_contact(r, today) for r in requests) if d]
    out = {"key": agency, "agency": next((r["agency"] for r in requests if r.get("agency")), agency),
           "requests": len(requests), "open": len(opened),
           "last": max(contact) if contact else None, "overdue": None, "basis": None, "clock_unknown": False}
    out["days"] = (today - out["last"]).days if out["last"] else None
    if not opened:
        return out | {"stage": "closed", "action": "nothing: recorded closed", "owner": "none", "tier1": "", "rank": "closed"}
    marks = [(r, m) for r in opened for m in r["overdue_marks"] if m.get("kind") != "unknown"]
    if marks:
        # AGE-3184 census 12-15: an agency with an estimated legal deadline (Oct 16) and a passed promised date (Oct 30)
        # read "Past due since Oct 30" here while Agencies past due and Waiting on agencies on the same Home counted
        # 61 days from Oct 16. The line now names the same day as those lists: the earliest past-due day up to today,
        # with how that day was set. Without such a day it keeps the old pick (on-record date first).
        passed = [(r, m) for r, m in marks if (day := cb._day(m.get("date"))) and day <= today]
        pick = (min(passed, key=lambda p: (cb._day(p[1].get("date")), _basis(p[1]) != "DATED")) if passed else
                sorted(marks, key=lambda p: (_basis(p[1]) != "DATED", str(p[1].get("date"))))[0])
        # sent: the dated send of the request the day comes from (AGE-3184 census 12-16, see cb.due_basis)
        out["overdue"], out["basis"], out["sent"] = pick[1], _basis(pick[1]), cb._sent(pick[0])
    out["clock_unknown"] = any(m.get("kind") == "unknown" for r in opened for m in r["overdue_marks"])
    top = sorted(opened, key=lambda r: _urgent(model, r))[0]
    stages = [_tl.STAGES.index(r["stage"]) for r in opened if r.get("stage") in _tl.STAGES]
    rank = "overdue" if marks else "ours" if top["next_action"].get("owner") in cb.OURS else "waiting"
    return out | {"stage": _tl.STAGES[max(stages)] if stages else "unknown", "rank": rank,
                  "action": top["next_action"].get("action"), "owner": top["next_action"].get("owner"),
                  "tier1": "; ".join("%s: %s" % (r.get("request_id"), cb._tier1(model, r)) for r in opened)}


def agency_rows(model, today, roster):
    groups = {}
    for r in cb._requests(model):
        groups.setdefault(r.get("agency_key") or "(no key)", []).append(r)
    rows = [_fold(model, today, key, reqs) | {"flag": ""} for key, reqs in groups.items()]
    if roster.get("state") == "ok":
        names = dict(roster["rows"])
        for row in rows:
            if row["key"] not in names:
                row["flag"] = "not in roster"
        rows += [{"key": k, "agency": n, "requests": 0, "open": 0, "last": None, "days": None, "overdue": None,
                  "basis": None, "clock_unknown": False, "stage": "-", "action": "", "owner": "", "tier1": "",
                  "rank": "empty", "flag": "no request on record in this run"} for k, n in roster["rows"] if k not in groups]
    return sorted(rows, key=lambda x: (RANK[x["rank"]], x["agency"] or x["key"]))


STATUS = {"overdue": "Past due", "ours": "Waiting for the team", "waiting": "Waiting for them", "closed": "Closed",
          "empty": "No request yet"}
COUNT_WORDS = (("overdue", "past due"), ("you", "waiting for you"), ("ours", "waiting for the team"),
               ("waiting", "waiting for them"), ("closed", "closed"), ("empty", "with no request yet"))


def _display(row):
    """The agency's name without a tracker prefix (as on Agencies)."""
    name = (row["agency"] or "").strip()
    if name.casefold().startswith("tracker:"):
        name = name.split(":", 1)[1].strip()
    return name or row["key"]


def _groups(row):
    """The count groups an agency falls in. A past-due agency whose next step is G's counts as past due and as
    waiting for you, so neither the lateness nor G's action drops out of the counts (#2312 review)."""
    if row["owner"] == "G" and row["rank"] in ("overdue", "ours"):
        return {"you", "overdue"} if row["rank"] == "overdue" else {"you"}
    return {row["rank"]}


def _line(row, today, step=True):
    """One plain sentence per agency (AGE-3184): where it stands and, when someone on our side acts, what is next.
    A past-due day keeps its year when it is not this year's (the line is the only place the day is shown).
    ``step=False`` leaves the next step out when the page already says it for this agency (Home's Next steps)."""
    status = "Waiting for you" if row["rank"] == "ours" and "you" in _groups(row) else STATUS[row["rank"]]
    if row["rank"] == "waiting" and row["clock_unknown"]:
        status = "Due date not known"
    text = esc(status)
    if row["rank"] == "overdue":
        day = cb._day((row["overdue"] or {}).get("date"))
        since = console_layout.day(day, year=day.year != today.year) if day else None
        text = '<strong class="overdue">Past due</strong>' + (" since " + esc(since) if since else "")
        if row["basis"] == "INFERRED":
            text += " (%s)" % cb.due_basis("submission_proxy", row.get("sent"))
    if step and row["rank"] in ("overdue", "ours"):
        text += ". " + esc(cb.plain_step(row["action"], row["owner"]))
    else:
        text += "."
    name = esc(_display(row))
    if row["requests"]:
        name = '<a href="/agency?agency=%s">%s</a>' % (esc(urllib.parse.quote(row["key"], safe="")), name)
    if row["flag"] == "not in roster":
        name += " (not on the agency list)"
    return "<li>%s: %s</li>" % (name, text)


def render_standing(model, today, legal_note=True, steps_said=frozenset()):
    """Home 'Where each agency stands' (AGE-3184, G 12-12 plain words): counts first, one line per agency folded.
    Home passes ``legal_note=False``: it says its legal note once for the whole page (console_home.LEGAL_NOTE).
    ``steps_said`` holds the agency keys whose next step Home's Next steps already says; their lines keep only
    where they stand."""
    out = ['<section id="standing"><h2>Where each agency stands</h2>']
    if model["timeline"]["state"] != "ok":
        return out[0] + '<p role="status">%s No agency rows can be shown.</p></section>' % esc(
            console_layout.unavailable_note("The request timeline", model["timeline"].get("code")))
    roster = load_roster(model["project"])
    partial = roster["state"] != "ok"  # without a readable agency list only agencies with a request are known
    if roster["state"] == "absent":
        out.append('<p role="status">Only agencies with a request are shown. The full agency list is not set up '
                   'here.</p>')
    elif partial:
        out.append('<p role="status">The agency list could not be read, so only agencies with a request are shown.</p>')
    rows = agency_rows(model, today, roster)
    if not rows:
        return "\n".join(out + ["<p>%s</p></section>" % ("No agency has a request yet." if partial else "No agencies yet.")])
    counts = [(sum(1 for r in rows if group in _groups(r)), words) for group, words in COUNT_WORDS]
    out.append('<p class="counts">%s</p>' % " · ".join("%d %s" % (n, words) for n, words in counts if n))
    out.append('<details><summary>See %s %d agenc%s%s</summary><ul>%s</ul></details>' % (
        "the" if partial else "all", len(rows), "y" if len(rows) == 1 else "ies", " with a request" if partial else "",
        "".join(_line(r, today, r["key"] not in steps_said) for r in rows)))
    if legal_note and any(r["rank"] == "overdue" for r in rows):
        out.append('<p class="muted">Past due is counted from our records. It is not a legal finding.</p>')
    return "\n".join(out + ["</section>"])
