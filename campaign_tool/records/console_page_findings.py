"""GET /findings: every finding the analysis lane holds, in every review state (DFCON17-10).

Read-only companion of ``/findings/review`` (which lists only findings waiting for a human). Reads the console's own
``--analysis-root`` through ``console_findings.load_all``: nothing is locked, created, written, approved or rejected, and no
journal entry is appended. Counts per review state and hold cover all readable findings; an optional state filter narrows
only the displayed rows. The signing payload, the finding hash, reasons, quotes and any path are never shown. An approved
finding is a completed human review, never clearance to publish; every other row says it cannot be published.
"""
import re
import urllib.parse

from . import analysis_config as ac, console_findings as cf, console_layout
from .outcomes.reading import esc

PATHS = ("/findings",)
NAV = ("Findings", 50)
CLAIM_CHARS, MAX_FACTS = 200, 20
# AGE-3184 live census 12-18: rows ended "review required; not publishable" (also under rejected and on-hold findings,
# which need no review) and "review complete; publication is a separate approval". Plain sentences; the review state
# itself is already the row's label, so the line says only what happens with publishing.
NOT_PUBLISHABLE = "Cannot be published."
APPROVED_NOTICE = "Not published. Publishing it needs a separate OK from you."
DECIDED = "Your decision is saved and shows after the next update."
NOT_CONFIGURED = "findings: not configured on this console"
STATES = {"unreviewed": "waiting for your review", "approved": "approved by you",
          "rejected": "rejected by you", "deferred": "on hold: the review record could not be read"}
FILTER_WORDS = {"unreviewed": "Waiting", "approved": "Approved", "rejected": "Rejected", "deferred": "On hold"}
HOLDS = {None: "no hold", "FINDING_UNREVIEWED": "waiting for your review", "FINDING_REJECTED": "rejected by you",
         "FINDING_REVIEW_DEFERRED": "on hold: the review record could not be read",
         "EVIDENCE_FINDING_MISSING": "the finding is missing from the records check"}
_HEX64, _HEX64_FOUND = re.compile(r"[0-9a-f]{64}"), re.compile(r"(?i)[0-9a-f]{64}")
_PATH = re.compile(r"(?<![\w:])/(?:[\w.~@+-]+/)+[\w.~@+-]*|\b[A-Za-z]:\\\S*|(?<![\w:/])~/\S*")
_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,59}")
_PAGE = re.compile(r"[1-9][0-9]{0,5}")
# The Agency page's collapsed request rows, reused for findings; no fonts, scripts or remote assets.
STYLE = """
.findings>details>summary{display:grid;grid-template-columns:1fr auto;align-items:center;gap:.12rem .65rem;
    padding:.85rem 0;list-style:none}
.findings>details>summary::-webkit-details-marker{display:none}
.findings>details>summary::after{content:"+";grid-column:2;grid-row:1/3;font-size:1.4rem;line-height:1}
.findings>details[open]>summary::after{content:"\u2212"}
.findings summary span{grid-column:1;font-size:.92rem;font-weight:500;color:var(--muted)}
.findings>details{border-top:1px solid var(--line)}
.findings>details>section{padding:0 0 1rem;overflow-wrap:anywhere}
.findings .muted,.finding-filter{font-size:.9rem;color:var(--muted)}
.finding-filter a{margin-inline:.15rem}
"""


def _text(value, limit=None):
    """Escaped free text: cut to limit characters, then any 64-hex hash or file path in it is replaced, never shown."""
    if not isinstance(value, str) or not value.strip():
        return "unknown"
    cut = value[:limit] + (" …" if limit and len(value) > limit else "")
    cut = _PATH.sub("[path withheld]", _HEX64_FOUND.sub("[hash withheld]", cut))
    return esc(cut)


def _state(row):
    value = row.get("review_state")
    return value if isinstance(value, str) and value in STATES else "unknown"


def _hold(row):
    """(hold key for counting, plain words); a code the page does not know stays out of the words."""
    code = row.get("hold_code")
    if code is None or (isinstance(code, str) and code in HOLDS):
        return code, HOLDS[code]
    if isinstance(code, str) and _CODE.fullmatch(code):
        return code, "held for another reason"
    return "unknown", "held for an unknown reason"


def _records(row):
    facts = row.get("facts")
    facts = facts if isinstance(facts, list) else []
    out = []
    for fact in facts[:MAX_FACTS]:
        fact = fact if isinstance(fact, dict) else {}
        sha, page = fact.get("source_sha256"), fact.get("page")
        page = str(page) if isinstance(page, (str, int)) and not isinstance(page, bool) else ""
        page = page if _PAGE.fullmatch(page) else "unknown"
        where = fact.get("where")
        out.append("record %s, %s" % (sha[:12] if isinstance(sha, str) and _HEX64.fullmatch(sha) else "unknown",
                                      where if isinstance(where, str) and where else "page %s" % page))
    if len(facts) > MAX_FACTS:
        out.append("and %d more" % (len(facts) - MAX_FACTS))
    return out


def _cited(records):
    """The same record page cited by several facts is listed once, with how often it is cited."""
    seen = {}
    for record in records:
        seen[record] = seen.get(record, 0) + 1
    return [r if n == 1 else "%s (cited %d times)" % (r, n) for r, n in seen.items()]


def _counts(title, counts, plain):
    items = "".join("<li>%s: %d</li>" % (esc(plain(key)), n) for key, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0] or "")))
    return "<h2>%s</h2><ul>%s</ul>" % (esc(title), items)


def _decided(row, held):
    """True when G already saved a decision on this exact finding that the next analysis tick has not applied."""
    return (str(row.get("agency")) + ":" + str(row.get("finding_id")), row.get("finding_sha256")) in held


def _row(row, held=frozenset(), names=None):
    """One finding, collapsed to agency, topic and review state; the claim and its sources open on demand. names:
    console_findings.office_names() (the Agencies list's name for the office; else its folder read as words)."""
    agency = row.get("agency") if isinstance(row.get("agency"), str) and ac.SLUG.fullmatch(row["agency"]) else None
    state = _state(row)
    notice = APPROVED_NOTICE if state == "approved" else NOT_PUBLISHABLE
    if cf.reviewable(row) and _decided(row, held):
        notice = "%s %s" % (esc(notice), esc(DECIDED))
    elif cf.reviewable(row):
        notice = '%s <a href="/findings/review">Review it</a>' % esc(notice)
    else:
        notice = esc(notice)
    code, hold = _hold(row)
    records = _records(row)
    facts = row.get("facts") if isinstance(row.get("facts"), list) else []
    pages = len({(f.get("source_sha256"), str(f.get("page"))) for f in facts if isinstance(f, dict)})
    return ('<details><summary>%s · %s<span>%s</span></summary><section>'
            '<p>%s</p><p class="muted">%s</p>%s<p class="muted">%s</p>'
            '<details class="tech"><summary>Technical details</summary><p>Finding %s · agency %s · topic %s</p>'
            '<p>Records cited: %s</p></details></section></details>' % (
                esc((names or {}).get(agency) or console_layout.words(agency) or "Unknown agency"),
                console_layout.words(_text(row.get("topic"), 120)),
                esc(STATES.get(state, "unknown")), _text(row.get("claim"), CLAIM_CHARS),
                "Based on %d page%s of records." % (pages, "" if pages == 1 else "s") if pages else "No records cited.",
                "" if code is None or hold == STATES.get(state) else '<p class="muted">%s</p>' % esc(hold.capitalize() + "."), notice,
                _text(row.get("finding_id"), 80), esc(agency or "unknown"), _text(row.get("topic"), 120),
                "; ".join(esc(r) for r in _cited(records)) or "none cited"))


def _filter_links(selected_state):
    links = []
    for state in STATES:
        current = ' aria-current="page"' if state == selected_state else ""
        query = urllib.parse.urlencode({"state": state})
        links.append('<a href="/findings?%s"%s>%s</a>' % (esc(query), current, esc(FILTER_WORDS[state])))
    if selected_state is not None:
        links.append('<a href="/findings">Clear filter</a>')
    return '<nav class="finding-filter" aria-label="Finding state filter"><p>Show only: %s</p></nav>' % " · ".join(links)


def _next(rows, broken, held=frozenset(), pending_ok=True):
    """The one task on this page: review what still waits for G, else nothing to do here.

    A finding G already decided (saved, not yet applied) is not waiting: the review page shows no form for it.
    When the saved decisions cannot be read, the count is not known and the box says so instead of guessing.
    """
    reviewable = [row for row in rows if cf.reviewable(row)]
    more = cf.unread_note(broken)
    if not pending_ok and reviewable:
        return ('<section class="task"><h2>Next for you</h2><p>We could not check which findings you already decided. '
                'Up to %d%s may wait for your review.%s</p><a class="task-primary" href="/findings/review">Review findings</a>'
                '</section>' % (len(reviewable), " of the findings we could read" if broken else "", more))
    waiting = sum(1 for row in reviewable if not _decided(row, held))
    if waiting:
        return ('<section class="task"><h2>Next for you</h2><p>%d finding%s wait%s for your review.%s</p>'
                '<a class="task-primary" href="/findings/review">Review findings</a></section>' % (
                    waiting, "" if waiting == 1 else "s", "s" if waiting == 1 else "", more))
    action = "No readable finding waits for your review." + more if broken else "No finding waits for your review."
    return '<section class="task"><h2>Nothing to review</h2><p>%s</p></section>' % action


def render_body(doc, selected_state=None, held=frozenset(), pending_ok=True, names=None):
    out = ["<h1>All findings</h1>", '<p class="purpose">Check what the records show. Nothing here is published.</p>']
    if doc is None:
        return "".join(out) + ('<p class="diag" role="status">This page is not set up yet. Ask the operator to connect '
                               'the findings folder.</p>') + console_layout.run_details(cf.TECH % (
                                   "<p>%s.</p>" % esc(NOT_CONFIGURED)))
    if doc["state"] != "ok":
        return "".join(out) + ('<p class="diag" role="status">We could not read the findings, so none are shown. '
                               'This does not mean there are none.</p>') + console_layout.run_details(cf.TECH % (
            "<p>Findings: unavailable (%s). Nothing is listed; this is not an empty list.</p>" % esc(doc["code"])))
    rows, broken = doc["rows"], doc["broken"]
    # AGE-3184 live census 12-15: an unreadable agency was said three times (a line above the box, the box, and "The
    # total is not known." under Findings). The task box says it once, with the count; a readable count is still never
    # called the total (Terra RETURN on #2276).
    out.append(_next(rows, broken, held, pending_ok))
    if broken and not rows:
        summary = "No findings could be read."
    elif broken:
        summary = "%d finding%s could be read." % (len(rows), "" if len(rows) == 1 else "s")
    else:
        summary = "%d finding%s in all." % (len(rows), "" if len(rows) == 1 else "s")
    states, holds = {}, {}
    for row in rows:
        states[_state(row)] = states.get(_state(row), 0) + 1
        holds[_hold(row)[0]] = holds.get(_hold(row)[0], 0) + 1
    out.append('<section class="task-list findings"><h2>Findings</h2><p role="status">%s</p>' % summary)
    if not rows:
        if not broken:
            out.append("<p>There are no findings yet.</p>")
        if selected_state is not None:
            out.append(_filter_links(selected_state))
    else:
        # The filter links only when they can narrow the list: rows in two or more states, or a filter already chosen
        # (live 12-15: "Show only: Waiting · Approved · Rejected · On hold" above a single finding).
        if len(states) > 1 or selected_state is not None:
            out.append(_filter_links(selected_state))
        shown = rows if selected_state is None else [row for row in rows if _state(row) == selected_state]
        if shown:
            out += [_row(r, held, names) for r in shown]
        else:
            out.append('<p role="status">No findings to show here.</p>')
    out.append("</section>")
    # AGE-3184 census 12-16: the box showed the code "(finding_inputs_unavailable)" in plain view; it is folded now.
    # The count lines stay as they are: the findings rehearsal reads "1 finding in every review state.".
    out.append(console_layout.run_details(
        ("<p>No findings could be listed from the readable agencies. The total for the analysis root is unknown.</p>"
         if broken and not rows else
         "<p>%d finding%s in every review state from the readable agencies only. The total for the analysis root is "
         "unknown.</p>" % (len(rows), "" if len(rows) == 1 else "s") if broken else
         "<p>%d finding%s in every review state.</p>" % (len(rows), "" if len(rows) == 1 else "s")) +
        ("<p>%d agency review%s could not be read, so %s findings are not listed.</p>%s" % (
            broken, "" if broken == 1 else "s", "its" if broken == 1 else "their",
            cf.TECH % "<p>finding_inputs_unavailable</p>") if broken else "") +
        _counts("By review state", states, lambda k: STATES.get(k, "unknown")) +
        _counts("By hold", holds, lambda k: HOLDS.get(k) or ("held for an unknown reason" if k == "unknown" else
                                                             "held for another reason (%s)" % k)) +
        "<p>This page cannot approve, turn down or publish anything. You decide a waiting finding on the Review "
        "findings page.</p>"))
    return "".join(out)


def serve(handler):
    selected_state = None
    try:
        query = urllib.parse.urlsplit(handler.path).query
        if query:
            [(name, selected_state)] = urllib.parse.parse_qsl(query, keep_blank_values=True, strict_parsing=True,
                                                              max_num_fields=1, errors="strict")
            if name != "state" or selected_state not in STATES:
                raise ValueError("invalid finding state filter")
    except ValueError:
        handler._fail(400)
        return True
    root = getattr(handler.server, "analysis_root", None)
    held, pending_ok = frozenset(), True
    if root is not None and handler.pin is not None and handler.server.decisions_dir is not None:
        try:  # the same saved-decision reader the review page uses to hide a decided finding's forms
            held = cf.pending(handler, root)
        except ValueError:
            pending_ok = False
    try:
        doc = None if root is None else cf.load_all(root)
        names = cf.office_names(handler, root, doc["rows"]) if doc is not None and doc["state"] == "ok" else {}
        body = render_body(doc, selected_state, held, pending_ok, names)
    except (TypeError, KeyError, AttributeError, ValueError):  # a row of an unexpected shape: said, never an empty list
        body = render_body({"state": "unavailable", "code": "finding_rows_invalid"})
    handler._send(200, console_layout.start("All findings", "Findings", task=True, page_style=STYLE) + body +
                  console_layout.END + "\n")
    return True
