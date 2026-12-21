"""Read-only console view of the documents the pipeline is holding (DF2222-07).

``records console-export`` writes ``console-model/holds.json`` inside the container from the existing ``records holds``
listing (``holds.build``, routes on, mail history at ``PROJECT/mail-history``): per outcome and fixed detail code the count,
and per item only the 12-hex prefix, outcome, detail code, attempt count and preservation route. No path, file name, text
or full hash is kept. ``GET /holds`` shows it; the live console computes the same rows. Nothing here releases, retries or
writes: the attended ``records holds release`` and the coordinator own the documents. An export without the file
reads ``holds: unavailable``, never an empty list.
"""
import json
import re
import urllib.parse
from collections import Counter
from pathlib import Path

from . import console_layout, holds, native_extract as ne, preserve_routes
from .extraction_failures import fixed_code
from .outcomes.reading import esc

NAME = "holds.json"
PREFIX = re.compile(r"[0-9a-f]{12}")
HELD = tuple(code for code in ne.OUTCOMES if code != ne.EXTRACTED)
PRESERVE_ATOMS = frozenset("preserve_" + s for s in ("pending", "in_progress", "done", "blocked", "inapplicable", "missing"))
LABEL = "read only; the coordinator owns these documents"
KEYS = ("sha256_prefix", "code", "detail_code", "attempts", "route")
RETRY, WAIT = "retry with records holds release (attended)", "wait for the next run"
SCOPE = "G scope decision"
STEPS = {ne.AWAITING_OCR: "review OCR readiness", ne.PARSER_MISSING: "operator checks parser availability",
         ne.DEFERRED: WAIT}
ROUTE_STEPS = {"R1": "coordinator reviews mail-copy adoption", "R2": "coordinator reviews legacy source",
               "R2s": "prepare approved supplement source", "R3": "custodian trusted validation required",
               "R4": SCOPE, "R5": SCOPE, "unavailable": "route evidence unavailable"}


class HoldsError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _detail(raw, preserve):
    """Sorted distinct fixed atoms of a (comma-separated) detail code; anything else is ``unlisted``."""
    atoms = set()
    for atom in raw.split(",") if isinstance(raw, str) else ():
        atoms.add(atom if (preserve and atom in PRESERVE_ATOMS) or atom == "accept_status_rejected"
                  else fixed_code(atom))
    return ",".join(sorted(atoms)) or "unlisted"


def _clean(item):
    """The exact five-field row of a listing item; ValueError on bad identity, outcome or attempt data."""
    prefix, code, attempts = item.get("sha256_prefix"), item.get("code"), item.get("attempts")
    if not (isinstance(prefix, str) and PREFIX.fullmatch(prefix) and code in HELD and type(attempts) is int
            and attempts >= 0):
        raise ValueError("holds_item_invalid")
    preserve = code == ne.PRESERVE_PENDING
    route = item.get("route")
    return {"sha256_prefix": prefix, "code": code, "detail_code": _detail(item.get("detail_code"), preserve),
            "attempts": attempts, "route": (route if route in preserve_routes.ROUTES else "unavailable") if preserve
            else None}


def _tally(items):
    counts, details = Counter(i["code"] for i in items), {}
    for i in items:
        details.setdefault(i["code"], Counter()).update(i["detail_code"].split(","))
    return ({c: counts[c] for c in HELD if c in counts}, {c: dict(sorted(details[c].items())) for c in HELD if c in counts})


def _body(items):
    order = {code: n for n, code in enumerate(HELD)}
    items = sorted(items, key=lambda i: (order[i["code"]], i["sha256_prefix"], i["detail_code"], i["attempts"],
                                         i["route"] or ""))
    counts, details = _tally(items)
    return {"state": "ok", "counts": counts, "detail_counts": details, "items": items}


def model(project):
    """The console-model body for the live project (read-only), or {"state": "unavailable", "code": ...}."""
    try:
        doc = holds.build(project, routes=True, mail_history=Path(project) / "mail-history")
        return _body([_clean(i) for i in doc["items"]])
    except holds.Unreadable:
        return {"state": "unavailable", "code": "holds_unreadable"}
    except (ValueError, KeyError, TypeError):
        return {"state": "unavailable", "code": "holds_invalid"}


def _dump(value):
    return json.dumps(value, sort_keys=True)


def validate(doc):
    """The pinned export's ok body (state, counts, detail_counts, items) or HoldsError; shares ``_clean`` and ``_tally``."""
    items = doc.get("items") if type(doc) is dict else None
    if type(items) is not list or set(doc) != {"schema", "source_project_id", "state", "counts", "detail_counts", "items"}:
        raise HoldsError("console_model_invalid")
    try:
        if any(type(i) is not dict or set(i) != set(KEYS) or _clean(i) != i for i in items):
            raise ValueError
        want = _body(items)
    except (ValueError, KeyError, TypeError):
        raise HoldsError("console_model_invalid") from None
    if want["items"] != items or any(_dump(doc[k]) != _dump(want[k]) for k in ("counts", "detail_counts")):
        raise HoldsError("console_model_invalid")  # canonical JSON: an exact int, never True or 1.0, and totals that match the rows
    return want


def step(item):
    """The fixed next-step wording (guidance only, not clearance)."""
    code = item["code"]
    if code == ne.PRESERVE_PENDING:
        return ROUTE_STEPS[item["route"]]
    if code in ne.RETRYABLE:
        return RETRY if item["attempts"] >= ne.MAX_ATTEMPTS else WAIT
    return STEPS.get(code, "review required")


def _table(title, head, rows, *, outcome_links=False):
    def cell(index, value):
        if outcome_links and index == 0:
            query = urllib.parse.urlencode({"outcome": value})
            return '<td><a href="/holds?%s">%s</a></td>' % (esc(query), esc(value))
        return "<td>%s</td>" % esc(value)

    cells = "".join("<tr>%s</tr>" % "".join(cell(n, c) for n, c in enumerate(row)) for row in rows)
    return ('<h3>%s</h3><div class="scroll"><table><thead><tr>%s</tr></thead><tbody>%s</tbody></table></div>'
            % (esc(title), "".join('<th scope="col">%s</th>' % esc(h) for h in head), cells))


# Plain words (AGE-3184): what each hold means and who does the next step. The codes stay under Technical details.
# Who acts is said once, in the box below (a document can wait for G), never as "this page only shows them".
PURPOSE = "Documents an office sent that we could not read or save yet."
WHAT = {ne.AWAITING_OCR: "Scanned pages waiting to be read", ne.CORRUPT: "The file is damaged or would not open",
        ne.INCOMPLETE: "Only part of the text could be read", ne.WORKBOOK_HELD: "A spreadsheet to check before reading",
        ne.PARSER_MISSING: "The reader for this file type is missing", ne.DECODER_NEEDED: "A file type we cannot read yet",
        ne.TIMEOUT: "Reading took too long", ne.NOT_ACCEPTED: "The text failed our checks",
        ne.ERROR: "Something went wrong while reading", ne.PRESERVE_PENDING: "Not saved to the archive yet",
        ne.DEFERRED: "Left for the next update"}
NEXT = {"review OCR readiness": "The team checks the scanned-page reader.",
        "operator checks parser availability": "The team installs the missing reader.",
        WAIT: "It is tried again on the next update.",
        RETRY: "It failed 3 times. The team decides whether to try again.",
        "review required": "The team checks it by hand.",
        "coordinator reviews mail-copy adoption": "The team checks the copy saved from the email.",
        "coordinator reviews legacy source": "The team checks the older copy.",
        "prepare approved supplement source": "The team prepares an approved extra copy.",
        "custodian trusted validation required": "Someone who holds the original must confirm it.",
        SCOPE: "You decide whether it belongs in the records.",
        "route evidence unavailable": "We could not tell how to save it. The team checks."}
STYLE = """
.holds{list-style:none;padding:0;margin:.25rem 0}.holds li{padding:.45rem 0;border-bottom:1px solid var(--line)}
.holds span,.holds details{display:block;color:var(--muted);font-size:.95rem}.tech{font-size:.9rem;color:var(--muted)}
"""
# A list of document numbers longer than this many parts ("1 to 3", "5", ...) folds under its count.
GLANCE = 4


def _count(n):
    return "%d document%s" % (n, "" if n == 1 else "s")


def _task(items, outcome=None):
    """The one thing to know: how many documents are held and whether any waits for G (a scope decision). On a
    filtered page that hides the documents waiting for G, the button opens the view that shows them."""
    if not items:
        return '<section class="task"><h2>Nothing on hold</h2><p>No documents are on hold.</p></section>'
    yours = [i for i in items if step(i) == SCOPE]
    retry = sum(1 for i in items if step(i) == WAIT)
    if yours:
        head = "Needs your decision"
        line = "%s on hold. %s need%s you to decide whether %s in the records. Tell the team.%s" % (
            _count(len(items)), _count(len(yours)), "s" if len(yours) == 1 else "",
            "it belongs" if len(yours) == 1 else "they belong",
            " The team handles the other %s." % ("one" if len(items) - len(yours) == 1 else len(items) - len(yours))
            if len(items) > len(yours) else "")
    else:
        head = "Nothing needs you"
        line = "%s on hold. The team is fixing them%s." % (
            _count(len(items)), "; %d %s tried again on the next update" % (retry, "is" if retry == 1 else "are")
            if retry else "")
    target = "#needs-you"
    if outcome is not None and all(i["code"] != outcome for i in yours):
        kinds = {i["code"] for i in yours}
        target = ("/holds?%s#needs-you" % urllib.parse.urlencode({"outcome": kinds.pop()}) if len(kinds) == 1
                  else "/holds#needs-you")
    button = '<a class="task-primary" href="%s">See which %s</a>' % (
        esc(target), "one" if len(yours) == 1 else "ones") if yours else ""
    return '<section class="task"><h2>%s</h2><p>%s</p>%s</section>' % (esc(head), esc(line), button)


def _parts(numbers):
    """Document numbers with runs shortened: [1, 2, 3, 5, 6] -> ["1 to 3", "5", "6"]."""
    runs = []
    for n in numbers:
        if runs and n == runs[-1][1] + 1:
            runs[-1][1] = n
        else:
            runs.append([n, n])
    parts = []
    for first, last in runs:
        parts += ["%d to %d" % (first, last)] if last - first > 1 else [str(n) for n in range(first, last + 1)]
    return parts


def _numbers(numbers):
    """Document numbers in words, runs shortened: [1, 2, 3, 5, 6] -> "Documents 1 to 3, 5 and 6"."""
    parts = _parts(numbers)
    if len(numbers) == 1:
        return "Document " + parts[0]
    return "Documents " + (" and ".join([", ".join(parts[:-1]), parts[-1]]) if len(parts) > 1 else parts[0])


def _which(numbers):
    """Which documents a line applies to: in the line when it reads at a glance, else folded under its count."""
    if len(_parts(numbers)) <= GLANCE:
        return "<span>%s</span>" % esc(_numbers(numbers))
    return "<details><summary>%s</summary>%s</details>" % (esc(_count(len(numbers))), esc(_numbers(numbers)))


def _group(code, items, start):
    """One collapsed block per kind of hold: what it means, then its next steps, each said once with the documents it
    applies to. AGE-3184 live census 12-17: one block of 27 documents said "The team checks it by hand. Tried 1 time."
    27 times; the page had a line for each of 371 documents. Live census 12-18: G's own step came third in its block,
    after about 250 document numbers; it now comes first, and each line says what happens before which documents."""
    steps = {}
    for n, i in enumerate(items, start):
        tried = " Tried %d time%s." % (i["attempts"], "" if i["attempts"] == 1 else "s") if i["attempts"] else ""
        steps.setdefault(NEXT.get(step(i), "The team checks it by hand.") + tried, []).append(n)
    order = sorted(steps.items(), key=lambda kv: not kv[0].startswith(NEXT[SCOPE]))  # stable: the rest keep order
    lines = ["<li>%s%s</li>" % (esc(words), _which(numbers)) for words, numbers in order]
    yours = any(step(i) == SCOPE for i in items)  # the block G must act on is open and is the task button's target
    return '<details%s><summary>%s\u00a0·\u00a0%d</summary><ul class="holds">%s</ul></details>' % (
        ' id="needs-you" open' if yours else "", esc(WHAT.get(code, "Held for another reason")), len(items), "".join(lines))


def _tech(doc, outcome):
    """The old tables (codes, 12-character prefixes, attempts, routes), kept for checking."""
    out = [_table("Totals", ("Outcome", "Held", "Detail codes"), [
        (c, n, ", ".join("%s %d" % kv for kv in doc["detail_counts"][c].items()))
        for c, n in doc["counts"].items()], outcome_links=True)]
    for code in doc["counts"]:
        if outcome is None or code == outcome:
            out.append(_table(code, ("Document", "Detail code", "Attempts", "Route", "Next step"),
                              [(i["sha256_prefix"], i["detail_code"], i["attempts"], i["route"] or "-", step(i))
                               for i in doc["items"] if i["code"] == code]))
    return '<details class="tech"><summary>Technical details</summary>%s</details>' % "".join(out)


def render(doc, outcome=None):
    """Plain words first (AGE-3184): how many documents are on hold and whether one needs G, then one folded block per
    kind of hold with one line per document; codes, prefixes and the old tables sit under Technical details."""
    out = ["<h1>Documents on hold</h1>", '<p class="purpose">%s</p>' % esc(PURPOSE)]
    caveat = ("<p>%s. Counts are the listing captured at export time (the current listing on a live console); the "
              "release itself is an attended step outside this console.</p>" % esc(LABEL))
    if doc.get("state") != "ok":
        out.append('<p role="status" class="diag">We could not load the list of documents on hold. This does not mean '
                   "there are none.</p>")
        out.append('<details class="tech"><summary>Technical details</summary><p>holds: unavailable</p></details>')
    else:
        items = doc["items"]
        out.append(_task(items, outcome))
        if outcome is not None:
            out.append('<p>Showing only: %s. <a href="/holds">Show all</a></p>' % esc(
                WHAT.get(outcome, "Held for another reason").lower()))
        number = 1
        for code in doc["counts"]:
            held = [i for i in items if i["code"] == code]
            if outcome is None or code == outcome:
                out.append(_group(code, held, number))
            number += len(held)
        if outcome is not None and outcome not in doc["counts"]:
            out.append('<p role="status">No documents on hold of this kind.</p>')
        if items:
            out.append(_tech(doc, outcome))
    out.append('<p><a href="/documents">Documents</a> <a href="/oversight">What needs attention</a></p>')
    return (console_layout.start("Documents on hold", page_style=STYLE, task=True) + "\n".join(out) + "\n" +
            console_layout.run_details(caveat) + console_layout.END + "\n")


def serve(handler):
    """GET /holds with an optional single held outcome. There is no POST route."""
    parts = urllib.parse.urlsplit(handler.path)
    if parts.path != "/holds":
        return False
    try:
        query = urllib.parse.parse_qs(parts.query, keep_blank_values=True, strict_parsing=True, max_num_fields=1)
    except ValueError:
        handler._fail(400)
        return True
    outcome = query.get("outcome", [None])[0]
    if query and outcome not in HELD:
        handler._fail(400)
        return True
    handler._send(200, render(handler.options["source"].holds(), outcome))
    return True
