"""GET /comparison[?agency=ID&status=S]: the pinned run's documentary policy comparison (DF1117L-01).

Read-only. Reads run-outputs/<pinned run>/comparison.json, written by outcomes/comparison.py, and from the same run's
received items how a cited page begins. Every row is a documentary screening that needs attorney review, never
a legal conclusion; an unreadable comparison is a diagnostic, never an empty table."""
import os
import re
import urllib.parse

from . import approval_queue as aq, console_export as ce, console_layout, console_snapshot as snap
from .outcomes import comparison as cmp
from .outcomes.reading import esc
from .outcomes.response_items import MAX_OUTPUT_BYTES

PATHS = ("/comparison",)
NAV = ("Policy comparison", 20)
STATUSES = ("meets", "gap", "unknown")
NO_INPUT = "No reviewed comparison input is installed; every row is unknown"
REVIEW = "needs attorney review; not a legal conclusion"
LEGINFO = re.compile(re.escape(cmp.BASE_URL) + r"\?lawCode=(?:CIV|GOV)&sectionNum=[0-9]+(?:\.[0-9]+)*\.")
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
# AGE-3184: each check's name and rule in plain words. The rule as written stays in Technical details, and a rule whose
# wording is not the one below (an older or edited comparison file) is shown as written, never replaced.
FIELDS = {"cpra_response_deadline": "Answer to a records request on time", "usage_policy_published": "Policy posted for the public",
          "authorized_users_training": "Who may use the system, and their training", "access_logs": "A log of every search",
          "authorized_purposes": "What the system may be used for", "custodian": "Person in charge of the system",
          "retention": "How long the policy says they keep data", "retention_practice": "How long they really keep data",
          "sharing_limits": "Who the policy says they may share with", "sharing_practice": "Who they really shared with",
          "audit_process": "Checks on use: what the policy says", "audit_practice": "Checks on use: what they really do",
          "accuracy_correction": "Fixing wrong plate reads", "safeguards": "Security safeguards",
          "public_comment": "Public comment before they started"}
# The exact rule wording each plain rule below was written for (outcomes/comparison: _cpra_row and CRITERIA, 12-14).
# Fixed copies on purpose: when the comparison writer rewords a rule, its new rows are shown as written until someone
# writes new plain words here, never under the old explanation.
WRITTEN = {
    "cpra_response_deadline": "Determination within 10 calendar days of confirmed receipt; a qualified written "
                              "unusual-circumstances extension is at most 14 additional days. Not a production deadline.",
    "retention_practice": "Compare observed retention only to supplied operative policy bounds for the same data layer; "
                          "policy modality and exceptions require review.",
    "sharing_practice": "Reconcile cited actual disclosures (not configured network access) to operative policy recipient, "
                        "purpose and approval restrictions; not a legal recipient determination.",
    "audit_practice": "Reconcile complete cited native audit evidence to the operative policy's audit process; missing "
                      "production is unknown, not proof no audit occurred.",
    "usage_policy_published": "Written policy publicly available; conspicuous online if a website exists.",
    "authorized_purposes": "Policy identifies authorized purposes.",
    "authorized_users_training": "Policy identifies authorized personnel/designations and training requirements.",
    "retention": "Policy states retention length and destruction decision process for the identified data layer; no "
                 "universal numerical limit asserted.",
    "sharing_limits": "Policy identifies sharing purposes, processes and restrictions; public-agency recipient scope, "
                      "actual disclosure and exceptions need separate review.",
    "audit_process": "End-user policy identifies monitoring and a periodic system-audit process; no fixed audit interval "
                     "asserted.",
    "access_logs": "Operator access records include date/time, query elements, username/affiliation and purpose; use "
                   "limited to authorized policy purposes.",
    "custodian": "Policy identifies responsible custodian/owner title.",
    "accuracy_correction": "Policy describes reasonable accuracy and error-correction measures.",
    "safeguards": "Operational, administrative, technical and physical safeguards are documented; adequacy not assessed.",
    "public_comment": "Public-agency operator provided public comment at a regular governing-body meeting before "
                      "implementation.",
}
UNMAPPED = ("No documentary comparison mapping supplied.", "We have no rule to compare this fact with.")
RULES = {
    # The writer moves a due date that falls on a weekend or holiday to the next working day (_cpra_row, rolled).
    "cpra_response_deadline": "Within 10 days of getting our request they must tell us whether they will release records. "
                              "With a written reason for unusual circumstances they may take up to 14 more days. When a "
                              "due date falls on a weekend or holiday, it moves to the next working day. This is not the "
                              "deadline to hand the records over.",
    "retention_practice": "How long they really keep data should fit the limit in their own policy for the same kind of "
                          "data.",
    "sharing_practice": "Who they really gave data to, and why, should fit who, why and with what approval their own policy "
                        "allows. Network access that is only set up does not count as sharing.",
    "audit_practice": "Their full records of checks should show they check use the way their policy says. Missing records "
                      "leave this not known; they do not prove no check happened.",
    "usage_policy_published": "They must have a written use policy open to the public, easy to find on their website if they "
                              "have one.",
    "authorized_purposes": "Their policy must say what the system may be used for.",
    "authorized_users_training": "Their policy must say which job titles may use the system and what training they need.",
    "retention": "Their policy must say how long they keep data and how they decide to delete it. The law sets no fixed "
                 "number of days.",
    "sharing_limits": "Their policy must say why, how and within what limits they share data. Who really received data "
                      "is a separate check.",
    "audit_process": "Their policy must say how they watch use of the system and check it from time to time. The law "
                     "sets no fixed schedule.",
    "access_logs": "Each search must be logged with the date and time, what was searched, who searched, their agency and "
                   "the reason. Use must stay within the purposes in their policy.",
    "custodian": "Their policy must name the job title of the person in charge of the system.",
    "accuracy_correction": "Their policy must say how they keep data accurate and fix mistakes.",
    "safeguards": "They must write down how they protect the data: rules for staff, computer security and physical "
                  "security. Whether these are good enough is not judged here.",
    "public_comment": "Before they started, the agency must have taken public comment at a regular public meeting of its "
                      "governing body, such as the city council.",
}
REASONS = {
    "missing_or_unqualified_evidence": "We have no checked record for this yet.",
    "missing_redacted_or_unresolved_fact": "The cited fact is missing, redacted or unresolved.",
    "practice_scope_policy_or_exceptions_unresolved": "The policy version, wording strength, native-record coverage or exceptions are unresolved.",
    "configured_access_is_not_actual_disclosure": "The cited event is configured access, not an actual disclosure.",
    "retention_bounds_or_data_layer_unresolved": "The retention bounds or data layer are unresolved.",
    "retention_data_layer_unresolved": "The retention data layer is unresolved.",
    "incomplete_or_contradictory_evidence": "The evidence is incomplete or contradicted.",
    "documentary_criteria_match": "The supplied cited documents match every documentary criterion.",
    "documentary_criterion_discrepancy": "The supplied cited documents show a discrepancy from at least one criterion.",
    "supplied_policy_shall_match": "What they do matches what their own policy requires.",
    "supplied_policy_shall_discrepancy": "What they do differs from what their own policy requires.",
    "supplied_policy_should_match": "What they do matches what their own policy recommends.",
    "supplied_policy_should_discrepancy": "What they do differs from what their own policy recommends. Their policy "
                                          "recommends it; it does not require it.",
    "documentary_timing_match": "The documented determination date is within the computed due date.",
    "documentary_timing_discrepancy": "The documented timing differs from the computed due date.",
    "determination_still_pending": "The determination is still pending and not yet past the computed due date.",
    "receipt_calendar_extension_or_determination_unresolved": "Receipt, calendar, extension or determination facts are unresolved.",
    "unmapped_fact_sheet_field": "The fact sheet has a field with no documentary comparison mapping.",
}
UNAVAILABLE = {"missing": "The comparison has not been written for this run yet.", "unsafe_or_unreadable": "The comparison file cannot be read safely.",
               "oversize": "The comparison file is larger than the console will read.", "invalid_json": "The comparison file is not valid JSON."}


def input_status_text(status):
    """Plain words (unescaped) for the artifact's input_status; never implies the input was approved."""
    if status == "fact_sheets_missing":
        return NO_INPUT
    if status == "fact_sheets_supplied":
        return "Fact sheets were supplied to this run; their contents are not reviewed or approved here."
    return "Input status %s is not recognised; nothing here implies the input was reviewed." % status


def _unavailable(code):
    return {"state": "unavailable", "code": code}


def _s(v, blank=True):
    if not isinstance(v, str) or not (blank or v.strip()):
        return False
    try:
        v.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _clean(node):
    if isinstance(node, str):
        return _s(node)
    if isinstance(node, dict):
        return all(_s(k) and _clean(v) for k, v in node.items())
    return all(map(_clean, node)) if isinstance(node, list) else True


def _row_ok(r):
    c, e = r.get("citation"), r.get("evidence")
    return (_s(r.get("agency_id"), False) and _s(r.get("field"), False) and r.get("status") in STATUSES
            and _s(r.get("expected")) and _s(r.get("reason")) and (r.get("request_id") is None or _s(r["request_id"]))
            and isinstance(c, dict) and _s(c.get("label")) and _s(c.get("url")) and _clean(r.get("observed"))
            and isinstance(e, list) and all(isinstance(x, dict) and _s(x.get("source_id")) and _s(x.get("locator")) for x in e))


def load_comparison(project, run_id):
    """{'state': 'ok', 'report': doc} for the pinned run, else {'state': 'unavailable', 'code': ...}."""
    root = run = None
    try:
        if not isinstance(run_id, str) or not ce.RUN_ID.fullmatch(run_id) or run_id in (".", ".."):
            return _unavailable("unsafe_or_unreadable")
        root = aq._open_chain(project)
        run = ce._open_chain(root, ["run-outputs", run_id])
        raw = None if run is None else snap._read_file(run, "comparison.json", MAX_OUTPUT_BYTES)
        if raw is None:
            return _unavailable("missing")
        doc = aq._strict_load(raw, "invalid_json")
        if not isinstance(doc, dict) or doc.get("schema") != cmp.SCHEMA:
            return _unavailable("schema_invalid")
        if doc.get("run_id") != run_id:
            return _unavailable("run_mismatch")
        gaps, rows = doc.get("inventory_gaps"), doc.get("rows")
        if not (_s(doc.get("disclaimer")) and _s(doc.get("input_status")) and _s(doc.get("as_of")) and DATE.fullmatch(doc["as_of"])
                and isinstance(gaps, list) and all(_s(g) for g in gaps) and isinstance(rows, list)
                and all(isinstance(r, dict) and _row_ok(r) for r in rows)):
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


def counts(rows):
    """{agency_id: {status: n}} over all given rows (every status key present)."""
    out = {}
    for r in rows:
        out.setdefault(r["agency_id"], dict.fromkeys(STATUSES, 0))[r["status"]] += 1
    return out


def reason_text(code):
    return REASONS.get(code) or "%s (no description yet)" % code


def parse_filters(path):
    """(agency|None, status|None) from the query, or None when it is malformed, duplicated, blank or unknown."""
    query = path.partition("?")[2]
    try:
        pairs = urllib.parse.parse_qsl(query, keep_blank_values=True, strict_parsing=bool(query), errors="strict")
    except (ValueError, UnicodeError):
        return None
    got = dict(pairs)
    if len(got) != len(pairs) or not set(got) <= {"agency", "status"} or any(not v.strip() or v != v.strip() for v in got.values()):
        return None
    status = got.get("status")
    return None if status is not None and status not in STATUSES else (got.get("agency"), status)


def _citation(c):
    label = esc(c["label"])
    return '<a href="%s" rel="noreferrer">%s</a>' % (esc(c["url"]), label) if LEGINFO.fullmatch(c["url"]) else label


# ---- plain words for G (AGE-3184) ---------------------------------------------------------------------------
PURPOSE = ("How each agency's records compare with the law and with the agency's own written policy on "
           "plate-reading cameras and records requests. It is a screening for a lawyer to check, not a legal "
           "conclusion.")
# AGE-3184 census 12-16: the report's own notice in G's words (the notice itself stays in Technical details).
ABOUT = ("A gap is a difference we found in the records, not proof that the law was broken. Records that are missing "
         "or blacked out do not prove an agency has no rules. A lawyer must check every row before anyone uses it.")
# "gap" stays the word: a documented difference from the rule, never a violation (see the disclaimer).
STATUS_WORDS = {"meets": "Matches", "gap": "Gap found", "unknown": "Not known"}
FILTER_WORDS = (("gap", "Gaps"), ("meets", "Matches"), ("unknown", "Not known"))
# What a filtered agency with no such check says ("No not known for this agency" read as nonsense, AGE-3184).
NONE_SHOWN = {"gap": "No gaps for this agency.", "meets": "No matches for this agency.",
              "unknown": "Every check for this agency could be made."}
ORDER = {"gap": 0, "unknown": 1, "meets": 2}  # what G acts on first
STYLE = """
.cmp-agencies{list-style:none;padding:0;margin:.5rem 0 1rem}.cmp-agencies li{margin:.35rem 0}.nw{white-space:nowrap}
.filters{display:flex;flex-wrap:wrap;align-items:center;gap:.5rem}
main .filters a{padding:0 .9rem;border:1px solid var(--line);border-radius:999px;text-decoration:none;background:var(--card)}
main .filters a[aria-current]{background:var(--mint);border-color:#7cc3b5;font-weight:700}
.cmp-row{border-top:1px solid var(--line)}.cmp-row>summary{padding:.65rem 0}.cmp-row p{margin:.4rem 0}
.cmp-unknown{border-top:1px solid var(--line)}.cmp-unknown>summary{padding:.65rem 0}.cmp-unknown .cmp-row{margin-left:1rem}
.st-gap{color:#8a1c00}.tech{font-size:.9rem;color:var(--muted)}
"""


def _observed(value):
    if not isinstance(value, dict):
        return "none" if value is None else "not shown (not key/value pairs)"
    pairs = ["%s: %s" % (esc(k), esc(v)) for k, v in value.items() if v is None or isinstance(v, (str, int, float, bool))]
    return "<br>".join(pairs) or "none"


def _label(r):
    field = FIELDS.get(r["field"]) or console_layout.words(r["field"])
    if r["field"] == "cpra_response_deadline":  # the reference code stays in Technical details (AGE-3184)
        field += " (one of their requests)" if r["request_id"] else " (no request recorded)"
    if str(r.get("reason", "")).startswith("supplied_policy_"):  # measured against their own policy, not the law
        field += " (their own policy)"
    return field


def _rule(r):
    """The plain rule, or None when the file's wording is not the one the plain words were written for."""
    if r["reason"] == "unmapped_fact_sheet_field":  # a fact-sheet field with no rule (outcomes/comparison.compare)
        return UNMAPPED[1] if r["expected"] == UNMAPPED[0] else None
    return RULES.get(r["field"]) if r["field"] in WRITTEN and r["expected"] == WRITTEN[r["field"]] else None


def _row(r, why=True):
    """One check, folded: its name and standing first; the rule, the reason and the law inside; raw data last.

    why=False leaves out the Why line (_unknown_why() said it once above). A not-known check concludes nothing, so it
    has no attorney-review line: the page's purpose and About this data say a lawyer checks every row."""
    evidence = "<br>".join("<code>%s</code> %s%s" % (esc(e["source_id"]), esc(e["locator"]), ", which begins “%s”" % esc(e["begins"])
                                                    if e.get("begins") else "") for e in r["evidence"]) or "not supplied"
    reason = REASONS.get(r["reason"]) or "No plain description yet (see Technical details)."
    plain = _rule(r)
    return ('<details class="cmp-row"><summary>%s: <strong class="st-%s">%s</strong></summary>'
            "<p><strong>The rule:</strong> %s</p>%s<p><strong>Law:</strong> %s</p>"
            '%s<details class="tech"><summary>Technical details</summary>%s'
            "<p>What the records show:<br>%s</p><p>Sources:<br>%s</p><p>Standing %s; reason %s</p>%s</details></details>" % (
                esc(_label(r)), esc(r["status"]), esc(STATUS_WORDS[r["status"]]), esc(plain or r["expected"]),
                "<p><strong>Why:</strong> %s</p>" % esc(reason) if why else "", _citation(r["citation"]),
                "" if r["status"] == "unknown" else '<p class="review">This %s.</p>' % REVIEW,
                "<p>The rule as written: %s</p>" % esc(r["expected"]) if plain else "",
                _observed(r.get("observed")), evidence, esc(r["status"]),
                esc(reason_text(r["reason"])),
                "<p>Request reference %s</p>" % esc(r["request_id"]) if r.get("request_id") else ""))


# The one Why line over several not-known checks with the same reason (_unknown_why()), in words for "these".
REASONS_EACH = {"missing_or_unqualified_evidence": "We have no checked record for any of these yet."}


def _unknown_why(unknown):
    """One Why line for not-known checks that share one reason, or "" (each check then keeps its own line).

    AGE-3184 census 12-16: with nothing checked yet, /comparison said "Why: We have no checked record for this yet." and
    "This needs attorney review; not a legal conclusion." 212 times each, once in every check, under a box that already
    says none could be made. A reason with no plain words, or a single check, keeps its own line."""
    reasons = {r["reason"] for r in unknown}
    if len(unknown) < 2 or len(reasons) != 1 or next(iter(reasons)) not in REASONS:
        return ""
    reason = next(iter(reasons))
    return '<p class="cmp-why"><strong>Why:</strong> %s</p>' % esc(
        REASONS_EACH.get(reason) or "The same for each check here: " + REASONS[reason])


def _rows(rows, status):
    """An agency's checks. In the All view the not-known ones sit under one closed line: the live census of 12-15 listed
    212 "Not known" rows open when nothing could be checked yet (AGE-3184). Picking "Not known" shows them open.
    Either way a reason they all share is said once, before them (_unknown_why())."""
    unknown = [r for r in rows if r["status"] == "unknown"]
    once = _unknown_why(unknown)
    known = "".join(_row(r) for r in rows if r["status"] != "unknown")
    listed = "".join(_row(r, why=not once) for r in unknown)
    if status is not None or not unknown:
        return known + once + listed
    return known + '<details class="cmp-unknown"><summary>%d check%s not known yet</summary>%s%s</details>' % (
        len(unknown), "" if len(unknown) == 1 else "s", once, listed)


def _href(agency=None, status=None):
    keep = [(k, v) for k, v in (("agency", agency), ("status", status)) if v is not None]
    return "/comparison" + ("?" + urllib.parse.urlencode(keep, quote_via=urllib.parse.quote) if keep else "")


def _tally(numbers):
    parts = [(numbers["gap"], "gap", "gaps"), (numbers["meets"], "matching", "matching"),
             (numbers["unknown"], "not known", "not known")]
    return ", ".join('<span class="nw">%d %s</span>' % (n, one if n == 1 else many) for n, one, many in parts)


def _task(every, shown, agency, status, facts_missing=False):
    """The one task box: how many gaps, and one button to see them (none when already shown or when there are none).
    "No gaps found" only when at least one check could be made: an all-unknown list is not an all-clear."""
    if not every:
        return '<section class="task"><h2>Nothing to compare</h2><p>This comparison lists no agencies or requests.</p></section>'
    gaps = sum(every[a]["gap"] for a in shown)
    places = sum(1 for a in shown if every[a]["gap"])
    if not gaps:
        known = sum(every[a]["meets"] for a in shown)
        unknown = sum(every[a]["unknown"] for a in shown)
        if not known:
            return ('<section class="task"><h2>Nothing checked yet</h2><p>%s%s</p></section>' % (
                "The check could not be made yet" if unknown == 1 else "None of the %d checks could be made yet" % unknown,
                ", because no checked agency facts were supplied." if facts_missing else "."))
        return ('<section class="task"><h2>No gaps found</h2><p>%d check%s %s, %d %s not known yet.</p></section>' % (
            known, "" if known == 1 else "s", "matches" if known == 1 else "match", unknown, "is" if unknown == 1 else "are"))
    button = "" if status == "gap" else '<a class="task-primary" href="%s">See the gaps</a>' % esc(_href(agency, "gap"))
    return ('<section class="task"><h2>%d gap%s found</h2><p>At %d agenc%s. Have a lawyer check a gap before anyone '
            'uses it.</p>%s</section>' % (gaps, "" if gaps == 1 else "s", places, "y" if places == 1 else "ies", button))


def render(loaded, agency=None, status=None, names=None):
    """names: console_page_facts.agency_names(), so each agency reads by its own name; None or {} keeps the key
    read as words (the agency key itself stays in the filter links)."""
    from .console_page_facts import agency_name  # imported here: console_page_facts reaches console_export
    out = [console_layout.start("Policy comparison", NAV[0], task=True, page_style=STYLE), "<h1>Policy comparison</h1>",
           '<p class="purpose">%s</p>' % esc(PURPOSE)]
    if loaded["state"] != "ok":
        sentence = ("The policy comparison has not been made for this records update yet." if loaded["code"] == "missing"
                    else "The policy comparison could not be read, so nothing is shown.")
        out.append('<section class="task"><h2>Nothing to show yet</h2><p>%s</p></section>' % esc(sentence))
        # AGE-3184 census 12-16: the box read "Policy comparison: unavailable: missing. ..." in plain view, a code
        # under the task box that already says it. The line stays byte for byte for checking (the console rehearsal
        # reads it), folded.
        out.append(console_layout.run_details(
            '<details class="tech"><summary>Technical details</summary><p role="status" class="diag">Policy '
            'comparison: unavailable: %s. %s</p></details>' % (
                esc(loaded["code"]), esc(UNAVAILABLE.get(loaded["code"]) or console_layout.reason(loaded["code"])))))
        return "".join(out) + console_layout.END + "\n"
    doc = loaded["report"]
    every = counts(doc["rows"])
    shown = sorted((a for a in every if agency in (None, a)), key=lambda a: (-every[a]["gap"], a))
    facts_missing = doc["input_status"] == "fact_sheets_missing"
    out.append(_task(every, shown, agency, status, facts_missing))
    nothing_known = bool(every) and not any(every[a]["gap"] or every[a]["meets"] for a in shown)
    if facts_missing:
        if not nothing_known:  # otherwise the task box already says it
            out.append('<p role="status">No checked agency facts were supplied yet, so every check shows as not known.</p>')
    elif doc["input_status"] != "fact_sheets_supplied":
        out.append('<p role="status">We cannot tell which agency facts this comparison used.</p>')
    if doc["inventory_gaps"]:
        out.append('<p role="status">Some lists of agencies or requests were missing, so this may not cover everyone.</p>')
    if every and not (nothing_known and status is None and agency is None):
        # Nothing known yet: each agency's line would only repeat "0 gaps, 0 matching, 15 not known" (the live page did
        # 15 times) and every filter would show the same list, so the box above and the agency sections say it once.
        # Any filter in use (agency or status) keeps the list and the filters: they are the way back to All.
        out.append('<ul class="cmp-agencies named">%s</ul>' % "".join(
            '<li><a href="%s">%s</a>: %s</li>' % (esc(_href(a, status)), esc(agency_name(a, names)), _tally(every[a]))
            for a in shown))
        current = ' aria-current="true"'
        out.append('<nav class="filters" aria-label="Show only">%s<a href="%s"%s>All</a></nav>' % (
            "".join('<a href="%s"%s>%s</a>' % (esc(_href(agency, s)), current if s == status else "", esc(words))
                    for s, words in FILTER_WORDS), esc(_href(agency)), current if status is None else ""))
    sections = []
    for a in shown:
        rows = sorted((r for r in doc["rows"] if r["agency_id"] == a and status in (None, r["status"])),
                      key=lambda r: ORDER[r["status"]])
        sections.append('<section class="task-list" aria-label="%s"><h2>%s</h2>' % (esc(agency_name(a, names)),
                                                                                      esc(agency_name(a, names))))
        sections.append(_rows(rows, status) if rows else "<p>%s</p>" % esc(NONE_SHOWN.get(status, "No checks for this agency.")))
        sections.append("</section>")
    if nothing_known and status is None and agency is None and len(shown) > 1:
        # AGE-3184 live census 12-15 17:45: with nothing checked yet the page still ran 14 agency headings, each over
        # one closed "15 checks not known yet" line, below a box that already says none could be made. G has nothing
        # to do there, so the agencies sit under one closed line; each keeps its own section inside.
        sections = ['<details class="cmp-all"><summary>See the checks for each agency · %d agencies</summary>' % len(shown),
                    *sections, "</details>"]
    out.extend(sections)
    # AGE-3184 census 12-16: the box read "Private documentary screening; REVIEW REQUIRED, not a legal conclusion. meets
    # means only the supplied cited documentary criteria match; ... us-ca law package status and revision as package
    # metadata ..." then "Input: ..." and "Missing inventory tables: none. As of 2026-...". What it means for G, in his
    # words; the report's own notice, input, tables and date stay for checking, folded.
    out.append(console_layout.run_details(
        "<p>%s</p><details class=\"tech\"><summary>Technical details</summary><p>%s</p><p>Input: %s</p>"
        "<p>Missing inventory tables: %s. As of %s.</p>%s</details>" % (
            esc(ABOUT), esc(doc["disclaimer"]), esc(input_status_text(doc["input_status"])),
            esc(", ".join(doc["inventory_gaps"]) or "none"), esc(doc["as_of"]),
            "<p>How the cited pages begin: unavailable (%s).</p>" % esc(loaded["unread"]) if loaded.get("unread") else "")))
    return "".join(out) + console_layout.END + "\n"


def serve(handler):
    if handler.path.partition("?")[0] != "/comparison":
        return False
    filters = parse_filters(handler.path)
    loaded = None if filters is None else load_comparison(handler.options["project"], handler.options["run_id"])
    if filters is None or (loaded["state"] == "ok" and filters[0] is not None
                           and filters[0] not in {r["agency_id"] for r in loaded["report"]["rows"]}):
        handler._fail(400, "Unknown filter", "The agency or status filter is not one this comparison has. Nothing was changed. Go back and pick a listed one.")
    else:
        from . import console_documents as cd
        from .console_page_facts import agency_names
        run = handler.options["project"], handler.options["run_id"]
        if loaded["state"] == "ok":  # a finding quotes the first line of the page it cites, whatever it found (received_items._resolve_evidence)
            model = cd.load(*run, pages=False)
            loaded["unread"] = model["received"].get("code")
            begins = {(str(i.get("original_sha256")), "page %s" % f.get("page")): f.get("quote")
                      for i in cd._items(model) for f in i.get("findings") or [] if isinstance(f, dict)}
            for e in (e for r in loaded["report"]["rows"] for e in r["evidence"]):
                e["begins"] = begins.get((e["source_id"].removeprefix("sha256:"), e["locator"]))
        handler._send(200, render(loaded, *filters, names=agency_names(*run)))
    return True
