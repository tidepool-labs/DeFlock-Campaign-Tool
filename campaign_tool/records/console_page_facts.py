"""GET /facts[?agency=ID]: what the pinned run's records say about each agency (DF1117L-02).

Read-only. Reads only run-outputs/<pinned run>/agency-factsheets.json (outcomes/factsheets.py). Statements are exact page-cited
source quotes, never adjudicated facts. Only a capped excerpt, a count/label and the page are shown; a 12-hex document prefix
appears only in a link target and under Technical details (with gap codes and the agency key): never a full hash, unit id,
filesystem path or document payload. Plain words and one task box per page (AGE-3184)."""
import collections
import os
import re
import urllib.parse

from . import approval_queue as aq, console_export as ce, console_layout, console_snapshot as snap
from .outcomes import factsheets as fs
from .outcomes.reading import esc

PATHS = ("/facts",)
NAV = ("Agency fact sheets", 21)
CAP = 300
BASIS = "NOT FOUND means no supported page-cited statement, not absence of conduct"
TITLE = "Agency fact sheets"
PURPOSE = ("Quotes from each agency's own records, word for word, with page numbers. They are not checked facts: open the "
           "document before you use one.")
NOT_FOUND_WORDS = "No quote found means none was found in the records read so far. It does not mean it did not happen."
STYLE = """
.agencies,.quotes{padding-left:1.1rem}.agencies li,.quotes li{margin:.5rem 0}.agencies span{color:var(--muted)}
.tech{font-size:.9rem;color:var(--muted)}
"""
FOUND, NOT_FOUND = "SOURCE STATEMENT \u2014 REVIEW REQUIRED", "NOT FOUND"
HEX64, TOKEN = re.compile(r"[0-9a-f]{64}"), re.compile(r"[a-z][a-z0-9_]{0,63}")
HIDDEN = re.compile(r"[0-9A-Fa-f]{64,}|(?<![\w/.])(?:~|/)(?:[\w.~-]+/)+[\w.~-]*|(?<!\w)[A-Za-z]:\\\S+|\brun-outputs/\S*")
UNAVAILABLE = {"missing": "The fact sheets have not been written for this run yet.", "unsafe_or_unreadable": "The fact-sheet file cannot be read safely.",
               "oversize": "The fact-sheet file is larger than the console will read.", "invalid_json": "The fact-sheet file is not valid JSON."}


def _unavailable(code):
    return {"state": "unavailable", "code": code}


def _clean(text):
    """Free text with full hashes (so unit ids too) and recognizable filesystem paths replaced; ordinary language is kept."""
    return HIDDEN.sub("[removed]", text)


def _s(v, blank=True):
    if not isinstance(v, str) or not (blank or v.strip()):
        return False
    try:
        v.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _statement_ok(x):
    c = x.get("citation") if isinstance(x, dict) else None
    return (isinstance(c, dict) and _s(x.get("quote")) and isinstance(c.get("document_sha256"), str) and HEX64.fullmatch(c["document_sha256"])
            and type(c.get("page")) is int and c["page"] > 0)


def _field_ok(f):
    st = f.get("statements") if isinstance(f, dict) else None
    return isinstance(st, list) and f.get("status") == (FOUND if st else NOT_FOUND) and all(map(_statement_ok, st))


def _agency_ok(a):
    gaps, fields = a.get("gaps"), a.get("fields")
    return (_s(a.get("agency_id"), False) and len(a["agency_id"]) <= 256 and a["agency_id"].isprintable() and _clean(a["agency_id"]) == a["agency_id"]
            and _s(a.get("agency")) and isinstance(gaps, list)
            and all(isinstance(g, dict) and isinstance(g.get("code"), str) and TOKEN.fullmatch(g["code"]) for g in gaps)
            and isinstance(fields, dict) and set(fields) == set(fs.FIELDS) and all(map(_field_ok, fields.values())))


def load_facts(project, run_id):
    """{'state': 'ok', 'report': doc} for the pinned run, else {'state': 'unavailable', 'code': ...}."""
    root = run = None
    try:
        if not isinstance(run_id, str) or not ce.RUN_ID.fullmatch(run_id) or run_id in (".", ".."):
            return _unavailable("unsafe_or_unreadable")
        root = aq._open_chain(project)
        run = ce._open_chain(root, ["run-outputs", run_id])
        raw = None if run is None else snap._read_file(run, "agency-factsheets.json", fs.MAX_OUTPUT_BYTES)
        if raw is None:
            return _unavailable("missing")
        doc = aq._strict_load(raw, "invalid_json")
        if not isinstance(doc, dict) or doc.get("schema") != fs.SCHEMA:
            return _unavailable("schema_invalid")
        if doc.get("run_id") != run_id:
            return _unavailable("run_mismatch")
        agencies, gaps = doc.get("agencies"), doc.get("gaps")
        if not (_s(doc.get("basis")) and BASIS in doc["basis"] and isinstance(gaps, list) and all(isinstance(g, str) and TOKEN.fullmatch(g) for g in gaps)
                and isinstance(agencies, list) and all(isinstance(a, dict) and _agency_ok(a) for a in agencies)
                and len({a["agency_id"] for a in agencies}) == len(agencies)):
            return _unavailable("shape_invalid")
        return {"state": "ok", "report": doc}
    except (snap.SnapshotError, aq.ApprovalQueueError) as error:
        return _unavailable(error.code if error.code in ("oversize", "invalid_json") else
                            "oversize" if error.code == "export_oversize" else "unsafe_or_unreadable")
    except (OSError, ce.ExportError):
        return _unavailable("unsafe_or_unreadable")
    except RecursionError:
        return _unavailable("shape_invalid")
    finally:
        for fd in (root, run):
            if fd is not None:
                os.close(fd)


def parse_agency(path):
    """(True, agency|None), or (False, None) when the query is malformed, duplicated, blank or has another key."""
    query = path.partition("?")[2]
    try:
        pairs = urllib.parse.parse_qsl(query, keep_blank_values=True, strict_parsing=bool(query), errors="strict")
    except (ValueError, UnicodeError):
        return False, None
    got = dict(pairs)
    if len(got) != len(pairs) or not set(got) <= {"agency"} or any(not v.strip() or v != v.strip() for v in got.values()):
        return False, None
    return True, got.get("agency")


def _name(a):
    """The agency as G knows it; a blank name falls back to its key read as words, never an empty link."""
    return _clean(a["agency"]).strip() or console_layout.words(a["agency_id"])


def agency_names(project, run_id):
    """{agency key: name} from this run's checked fact sheets (the ledger's own agency names), for pages that would
    otherwise show a key read as words ("Slo sheriff"). Read-only. A blank name is left out.

    An office with no fact sheet takes the name the request list gives it, the name the Agencies list shows
    (AGE-3184 census 12-16: Documents headed "Santa maria pd", "Oceano csd", "Santa barbara so" and "County planning"
    while Agencies said "Santa Maria Police", "Oceano Community Services District", ...); an office the list names two
    ways takes its first request's name, as its agency page heading does. {} when neither
    can be read, so callers keep their old wording."""
    names = _request_names(project, run_id)
    loaded = load_facts(project, run_id)
    if loaded["state"] == "ok":
        names.update((a["agency_id"], _clean(a["agency"]).strip()) for a in loaded["report"]["agencies"]
                     if _clean(a["agency"]).strip())
    return names


def _request_names(project, run_id, seen=None):
    """{agency key: its one display name on the request list}; {} when the list cannot be read. Reads only the run's
    timeline, with the same checks console_board.load makes before the Agencies list uses it. ``seen``, when given,
    is a set that receives every office key the list names (list_names())."""
    from . import console_board, console_documents as cd  # imported here: console_board reaches this module
    from .outcomes import timeline as _tl

    try:
        timeline = cd._read(cd._check_run(project, run_id) / "outcomes" / "timeline.json", _tl.SCHEMA)
        doc = timeline.get("doc")
        if timeline.get("state") != "ok" or doc.get("run_id") != run_id or not console_board._timeline_ok(doc):
            return {}
        found = {}
        for row in doc.get("requests", []):
            key = row.get("agency_key")
            if isinstance(key, str) and isinstance(row.get("agency"), str) and row["agency"].strip():
                found.setdefault(key, console_board._name(row))
        # One office, one name: an office the list names two ways goes by its first request's name, as its agency page
        # heading, Home and the Agencies list name it (console_board.office_names; AGE-3184 census 12-17: Drafts and
        # Questions said "Grover Beach" while Home said "City of Grover Beach / Grover Beach Police Department").
        # A name holding a hash or a file path is not used at all (RETURN #2535): the office keeps its old wording,
        # never "[removed]".
        names = {key: name for key, name in found.items() if _clean(name) == name}
        if seen is not None:
            seen.update(found)
        return names
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def agency_name(key, names):
    """The agency's name from agency_names(), else its key read as words (the old wording)."""
    return (names or {}).get(key) or console_layout.words(key) or key


def list_names(project, run_id):
    """{agency key: name} as the Agencies list shows it, for a page that may have no run. {} when there is none or the
    names cannot be read, so callers keep their old wording: a name never makes a page or a draft unavailable.

    The Agencies list names an office by its request-list name, not its fact sheet's (RETURN #2555: a list saying
    "Alpha Police" beside letters saying "Alpha Police Department" is the two-name confusion this removes). So an office
    on the request list takes that name (its first request's, when the list names it two ways), and none at all when
    the name is unusable (old wording); only an office the list does not name takes its fact sheet's name
    (agency_names())."""
    if not run_id:
        return {}
    try:
        names = agency_names(project, run_id)
        listed = set()
        shown = _request_names(project, run_id, listed)
        names = {key: name for key, name in names.items() if key not in listed}
        names.update(shown)
        return names
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def letter_offices(offices, names):
    """{draft id: (office key, name)} with each office named as the Agencies list names it (display only).

    AGE-3184 census 12-16: Drafts, Home and a letter's page named a letter's office by the mail history's short name
    ("County Sheriff", "Grover Beach", "Cal Poly") while the Agencies list said "San Luis Obispo County Sheriff-Coroner",
    "City of Grover Beach / Grover Beach Police Department", ...; "County Sheriff" sat next to "Kern County Sheriff".
    The key and every check that reads the mail history's own name stay as they were; an office the list does not
    name keeps its old name."""
    return {ident: (key, (names or {}).get(key) or name) for ident, (key, name) in offices.items()}


def _tech(rows):
    """Collapsed debugging box: the raw keys, document short ids and codes G does not need to act."""
    return '<details class="tech"><summary>Technical details</summary>%s</details>' % "".join(rows)


def _quotes(a):
    return [(key, label, a["fields"][key]["statements"]) for key, (label, _) in fs.FIELDS.items()]


def _summary(a):
    found = [(label, len(st)) for _, label, st in _quotes(a) if st]
    if not found:
        return "No quotes found yet"
    total = sum(n for _, n in found)
    return "%d quote%s: %s" % (total, "" if total == 1 else "s", ", ".join("%s (%d)" % (esc(label), n) for label, n in found))


def _list(doc):
    agencies = doc["agencies"]
    if not agencies:
        return ['<section class="task"><h2>No agencies yet</h2><p>The fact sheets do not list any agency yet.</p></section>']
    found = [a for a in agencies if any(st for _, _, st in _quotes(a))]
    # AGE-3184 live census 12-15: "Quotes found for 0 of 14 agencies", then 14 lines each saying "No quotes found
    # yet". Agencies with quotes are listed open; the ones with none share one closed box with their count.
    # Census 12-16: under "No quotes found yet" the "0 of 14" line said it again with a 0; it now names the count.
    n = len(agencies)
    out = ['<section class="task"><h2>%s</h2><p>%s</p></section>' % (
        ("%d agenc%s" % (n, "y" if n == 1 else "ies"), "Quotes found for %d of %d agencies." % (len(found), n))
        if found else ("No quotes found yet", "The one agency has no quote yet." if n == 1
                       else "None of the %d agencies has a quote yet." % n))]
    if found:
        out.append('<ul class="agencies">%s</ul>' % "".join(
            '<li><a href="/facts?agency=%s">%s</a><br><span>%s</span></li>' % (
                esc(urllib.parse.quote(a["agency_id"], safe="")), esc(_name(a)), _summary(a)) for a in found))
    none = [a for a in agencies if a not in found]
    if none:  # the count first, in words (census 12-16: "See the agencies · 14")
        out.append('<details class="none-found"><summary>%s</summary><ul class="agencies">%s</ul></details>' % (
            ("%d with no quotes yet" % len(none)) if found else (
                "See the agency" if len(none) == 1 else "See the %d agencies" % len(none)), "".join(
                '<li><a href="/facts?agency=%s">%s</a></li>' % (esc(urllib.parse.quote(a["agency_id"], safe="")),
                                                                esc(_name(a))) for a in none)))
    out.append("<p>%s</p>" % esc(NOT_FOUND_WORDS))
    out.append(_tech(["<ul>%s</ul>" % "".join("<li>%s: %s</li>" % (esc(_name(a)), esc(a["agency_id"])) for a in agencies)]))
    return out


def _detail(a):
    docs = esc("/documents?agency=" + urllib.parse.quote(a["agency_id"], safe=""))
    out = ['<p><a href="/facts">All agencies</a> · <a href="%s">Documents from this agency</a></p>' % docs]
    cited, missing = [], []
    for key, label, statements in _quotes(a):
        if not statements:
            missing.append(label)
            continue
        items = []
        for s in statements:
            text, c = _clean(s["quote"]), s["citation"]
            prefix = c["document_sha256"][:12]
            items.append('<li><q>%s</q>%s<br>Page %d · <a href="/document?id=%s">Open the document</a></li>' % (
                esc(text[:CAP]), " (cut)" if len(text) > CAP else "", c["page"], prefix))
            cited.append("<li>%s: document %s page %d</li>" % (esc(label), prefix, c["page"]))
        out.append('<h2>%s</h2><ul class="quotes">%s</ul>' % (esc(label), "".join(items)))
    if not cited:
        out.insert(0, '<section class="task"><h2>No quotes found yet</h2><p>%s</p></section>' % esc(NOT_FOUND_WORDS))
    elif missing:
        out.append("<h2>No quote found yet</h2><p>%s.</p><p>%s</p>" % (esc(", ".join(missing)), esc(NOT_FOUND_WORDS)))
    gaps = sorted(collections.Counter(g["code"] for g in a["gaps"]).items())
    if gaps:
        out.append('<p class="diag" role="status">Some pages from this agency could not be read fully, so quotes may '
                   "be missing.</p>")
    out.append(_tech(["<p>Agency key: %s</p>" % esc(a["agency_id"]), "<ul>%s</ul>" % "".join(cited) if cited else "",
                      "<p>Coverage gaps:</p>" + ("<ul>%s</ul>" % "".join("<li>%s: %d</li>" % (esc(c), n) for c, n in gaps)
                                                 if gaps else "<p>none recorded</p>")]))
    return out


def _page(title, body, basis):
    # AGE-3184 census 12-16: "About this data" read "Exact source excerpts; NOT FOUND means no supported page-cited
    # statement, not absence of conduct." The page already says what "no quote found" means (NOT_FOUND_WORDS) and shows
    # no "NOT FOUND"; the fact sheets' own wording stays for checking, folded.
    return (console_layout.start(title, NAV[0], page_style=STYLE, task=True) + "\n".join(body) + "\n" +
            console_layout.run_details(_tech(["<p>%s</p>" % basis])) + console_layout.END + "\n")


def render(loaded, agency=None):
    """(status, html). An unknown agency is a 404 with the same heading, never an empty detail."""
    head = ["<h1>%s</h1>" % TITLE, '<p class="purpose">%s</p>' % esc(PURPOSE)]
    if loaded["state"] != "ok":
        body = head + ['<div role="status" class="diag">The fact sheets could not be read. This does not mean nothing '
                       "was found.</div>", _tech(["<p>Agency fact sheets: unavailable: %s. %s</p>" % (
                           esc(loaded["code"]), esc(UNAVAILABLE.get(loaded["code"]) or console_layout.reason(loaded["code"])))])]
        return 200, _page(TITLE, body, esc(BASIS) + ".")
    doc = loaded["report"]
    basis, status = esc(_clean(doc["basis"])), 200
    if doc["gaps"]:
        head += ['<p class="diag" role="status">Some records could not be checked, so quotes may be missing.</p>',
                 _tech(["<p>Run-level coverage gaps: %s.</p>" % esc(", ".join(sorted(set(doc["gaps"]))))])]
    if agency is None:
        return status, _page(TITLE, head + _list(doc), basis)
    found = next((a for a in doc["agencies"] if a["agency_id"] == agency), None)
    if found is None:
        return 404, _page(TITLE, head + ['<p>This agency is not in the fact sheets. <a href="/facts">All agencies</a></p>'],
                          basis)
    head[0] = "<h1>%s</h1>" % esc(_name(found))
    return status, _page(_name(found), head + _detail(found), basis)


def serve(handler):
    if handler.path.partition("?")[0] != "/facts":
        return False
    ok, agency = parse_agency(handler.path)
    if not ok:
        handler._fail(400, "Unknown filter", "The agency filter is not valid. Nothing was changed. Go back and pick a listed agency.")
    else:
        handler._send(*render(load_facts(handler.options["project"], handler.options["run_id"]), agency))
    return True
