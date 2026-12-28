"""Private, read-only, text-free "machine reading" of one run's follow-up state and route (FLK-REC-8).

``read`` calls the existing classifier and router for one exact run and keeps only ask NUMBERS, the display state,
flags, route pattern and a reason from the router's fixed vocabulary. It never copies ask text, response text, quotes,
evidence, queue ids or caught error text. ``render`` is a pure, form-free section for the agency and review pages.
Machine leads only: review required, not a legal finding, not an approval.
"""
import re
from functools import cache, partial
from operator import call

from . import followup_clock, followup_route, followup_state
from .outcomes import timeline
from .outcomes.reading import esc

LABEL = "machine reading, review required"
CODE = "followup_reading_unavailable"
NOT_IN_EXPORT = "not in this export"
GROUPS = ("produced", "withheld", "audit_no_records", "other_no_records", "not_addressed")
STATES = frozenset({"closed", "clarification", "unknown", "silence", "extension", "withheld", "partial", "no_records",
                    "answered", "waiting"})
FLAGS = frozenset({"open_tier1", "audit_items_no_records", "extension_limit_exceeded", "items_not_rated",
                   "register_issues", followup_state.IDENTITY_HOLD})
PATTERNS = frozenset({"blanket_denial", "audit_no_documents", "no_records", "partial_production", "closed_new_request",
                      "silence", "extension", "records_contradict_policy", "vague_answer"})
REASONS = frozenset({"coverage_table_invalid", "coverage_unreconciled", "contradiction_evidence_unavailable",
                     "contradiction_findings_ambiguous", "reviewed_contradiction", "vague_answer_evidence_ambiguous",
                     "vague_answer; cited denial not tied to items (machine reading, not a finding)",
                     followup_state.IDENTITY_HOLD})
RULE = re.compile(r"rule (10|[1-9]); records_contradict_policy and vague_answer require a reviewed finding")
MAX_REQUESTS = 5000
MAX_ASKS = 10000
MAX_TEXT = 256
ENVELOPE = {"schema", "source_project_id"}
DOC_KEYS = {"state", "run_id", "as_of", "requests"}
ROW_KEYS = {"agency_key", "request_id", "ledger_request_id", "state_source", "display_state", "flags", "item_needs",
            "route_source", "pattern", "reason"}


def unavailable(run_id=None):
    return {"state": "unavailable", "run_id": run_id if isinstance(run_id, str) else None, "code": CODE}


def _text(value, allow_none=False):
    if value is None:
        return allow_none
    return type(value) is str and 0 < len(value) <= MAX_TEXT


def _number(value):
    return type(value) is int and value > 0


def _needs_ok(needs):
    if type(needs) is not dict or set(needs) != set(GROUPS):
        return False
    seen = set()
    for key in GROUPS:
        values = needs[key]
        if type(values) is not list or not all(_number(n) for n in values) or values != sorted(set(values)):
            return False
        if seen.intersection(values):
            return False
        seen.update(values)
    return len(seen) <= MAX_ASKS


def _row_ok(row):
    if type(row) is not dict or set(row) != ROW_KEYS:
        return False
    if not (_text(row["agency_key"]) and _text(row["request_id"]) and _text(row["ledger_request_id"], True)):
        return False
    if row["state_source"] == "ok":
        flags = row["flags"]
        if (row["display_state"] not in STATES or type(flags) is not list
                or not all(type(flag) is str and flag in FLAGS for flag in flags)
                or len(set(flags)) != len(flags) or not _needs_ok(row["item_needs"])):
            return False
    elif row["state_source"] == "unavailable":
        if (row["display_state"], row["flags"], row["item_needs"]) != (None, None, None):
            return False
    else:
        return False
    if row["route_source"] == "ok":
        pattern, reason = row["pattern"], row["reason"]
        if pattern is not None and (type(pattern) is not str or pattern not in PATTERNS):
            return False
        return type(reason) is str and (reason in REASONS or RULE.fullmatch(reason) is not None)
    return row["route_source"] == "unavailable" and (row["pattern"], row["reason"]) == (None, None)


def validate(doc, run_id=None):
    """The ok reading document when it has exactly the bounded text-free shape (and run), else None."""
    if type(doc) is not dict or not set(doc) <= DOC_KEYS | ENVELOPE or not DOC_KEYS <= set(doc):
        return None
    if doc["state"] != "ok" or not _text(doc["run_id"]) or (run_id is not None and doc["run_id"] != run_id):
        return None
    if not _text(doc["as_of"]) or type(doc["requests"]) is not list or len(doc["requests"]) > MAX_REQUESTS:
        return None
    keys = set()
    for row in doc["requests"]:
        if not _row_ok(row):
            return None
        key = (row["agency_key"], row["request_id"])
        if key in keys:
            return None
        keys.add(key)
    return doc


def _state_rows(project, run_id, ask):
    """(states, identity holds, ratings, register rows) for the exact run, or raise: required sources must exist and
    be regular. A held request joins to no rating and no register row."""
    root = followup_state.received_items._safe_dir(project)
    outcomes = root / "run-outputs" / run_id / "outcomes"
    states = ask(followup_state.classify_run, root, run_id, ask)
    held = followup_state._held_keys(states)
    ratings = followup_state._index(ask(followup_state._read, outcomes / "response-items.json")["requests"], omit=held)
    register = followup_clock.read_register(root, run_id, partial(ask, followup_state.response_items._read_bytes))
    if register is None or register["as_of"] != states["as_of"]:
        raise ValueError("followup_reading_register")
    return states, held, ratings, register["requests"]


def _held_rows(register_rows, held):
    """One generic hold row under every name (public or ledger id) of a held request, so that a letter or page which
    names one by either id shows the hold. No owner, ledger join or item scope is picked."""
    names = sorted({name for row in register_rows if followup_state._request_key(row) in held
                    for name in timeline.request_aliases(row)})
    return [{"agency_key": agency, "request_id": ref, "ledger_request_id": None, "state_source": "ok",
             "display_state": "unknown", "flags": ["register_issues", followup_state.IDENTITY_HOLD],
             "item_needs": {g: [] for g in GROUPS}, "route_source": "ok", "pattern": None,
             "reason": followup_state.IDENTITY_HOLD} for agency, ref in names]


def _routes(project, run_id, ask):
    try:
        return {(r["agency_key"], r["request_id"]): r for r in followup_route.route_run(project, run_id, ask=ask)}
    except Exception:  # route-only failure: the partition stays visible, pattern and reason become unknown
        return None


def read(project, run_id):
    """Project the selected run's machine reading. Never raises; global source failure is a content-free unavailable."""
    try:
        if not isinstance(run_id, str) or timeline._RUN_ID.fullmatch(run_id) is None:
            return unavailable()
        ask = cache(call)
        states, held, ratings, register_rows = _state_rows(project, run_id, ask)
        register = followup_state._index(register_rows, omit=held)
        routes = _routes(project, run_id, ask)
        rows = []
        for state in states["requests"]:
            key = (state["agency_key"], state["request_id"])
            if key in held:
                continue
            ledger = (register.get(key) or {}).get("ledger_request_id")
            row = {"agency_key": key[0], "request_id": key[1], "ledger_request_id": ledger if isinstance(ledger, str) and ledger else None,
                   "state_source": "ok", "display_state": state["state"], "flags": list(state["flags"]),
                   "item_needs": {g: list(state["item_needs"][g]) for g in GROUPS},
                   "route_source": "unavailable", "pattern": None, "reason": None}
            route = (routes or {}).get(key)
            if key not in ratings:  # not rated: never guessed from an empty or asked scope
                row.update(state_source="unavailable", display_state=None, flags=None, item_needs=None)
            elif route is not None:
                row.update(route_source="ok", pattern=route.get("pattern"), reason=route.get("reason"))
            rows.append(row)
        rows += _held_rows(register_rows, held)
        doc = {"state": "ok", "run_id": run_id, "as_of": states["as_of"], "requests": rows}
        return doc if validate(doc, run_id) is not None else unavailable(run_id)
    except Exception:  # no caught text is ever copied
        return unavailable(run_id)


# ---- lookup and rendering ---------------------------------------------------------------------------------

def find(reading, agency_key, request_id, ledger_request_id=None):
    """The one row for this agency and request (exact id or explicit same-agency ledger alias), else None.
    Identity-hold rows all say the same thing, so a request whose two ids are both held still finds the hold."""
    if type(reading) is not dict or reading.get("state") != "ok" or type(reading.get("requests")) is not list:
        return None
    ids = {request_id} | ({ledger_request_id} if ledger_request_id else set())
    found = [r for r in reading["requests"] if r["agency_key"] == agency_key
             and (r["request_id"] in ids or (r["ledger_request_id"] is not None and r["ledger_request_id"] in ids))]
    held = found and all(followup_state.IDENTITY_HOLD in (r["flags"] or ()) for r in found)
    return found[0] if held or len(found) == 1 else None


def no_entry(reading, agency_key, request_id):
    """True only when the reading loaded and no row at all is for this agency and request (AGE-3184): there is then
    nothing to read or check. A missing, foreign or unreadable reading, or two rows for one request, is not this."""
    if type(reading) is not dict or reading.get("state") != "ok" or type(reading.get("requests")) is not list:
        return False
    return not any(type(r) is dict and r.get("agency_key") == agency_key
                   and request_id in (r.get("request_id"), r.get("ledger_request_id")) for r in reading["requests"])


def _list(values):
    return ", ".join(str(n) for n in values) if values else "none"


def render(reading, agency_key, request_id, *, ledger_request_id=None, draft_run_id=None, request_number=None):
    """One labelled, read-only section. No form, button or hidden input."""
    region = LABEL if request_number is None else "Request %d · %s" % (request_number, LABEL)
    out = ['<section class="machine-reading" aria-label="%s"><h3>%s</h3>' % (esc(region), esc(LABEL)),
           "<p>Private machine lead for the selected run; our records, not a legal finding. Nothing is approved or sent.</p>"]
    state = reading.get("state") if type(reading) is dict else None
    if state == "not_in_export":
        out.append("<p>%s</p>" % esc(NOT_IN_EXPORT))
        return "".join(out + ["</section>"])
    row = find(reading, agency_key, request_id, ledger_request_id) if state == "ok" else None
    if row is None:
        out.append("<p>Reading: unknown</p>")
        return "".join(out + ["</section>"])
    out.append("<p>Selected run %s, as of %s.%s</p>" % (esc(reading["run_id"]), esc(reading["as_of"]), (
        " This draft was created from run %s." % esc(draft_run_id)) if draft_run_id and draft_run_id != reading["run_id"] else ""))
    ok = row["state_source"] == "ok"
    out.append("<dl><dt>State</dt><dd>%s</dd><dt>Flags</dt><dd>%s</dd>" % (
        esc(row["display_state"] if ok else "unknown"), esc(_list(row["flags"]) if ok else "unknown")))
    for group in GROUPS:
        out.append("<dt>Asks %s</dt><dd>%s</dd>" % (esc(group.replace("_", " ")), esc(_list(row["item_needs"][group]) if ok else "unknown")))
    routed = row["route_source"] == "ok"
    out.append("<dt>Route pattern</dt><dd>%s</dd><dt>Route reason</dt><dd>%s</dd></dl>" % (
        esc((row["pattern"] or "none") if routed else "unknown"), esc(row["reason"] if routed else "unknown")))
    return "".join(out + ["</section>"])


# ---- the same reading in plain words (AGE-3184) ---------------------------------------------------------------
# One entry per value of the fixed vocabularies above; a value with no words is left out, never shown as a code.
STATE_WORDS = {
    "closed": "They closed the request.",
    "clarification": "They asked us to make the request clearer.",
    "unknown": "We could not tell where this request stands.",
    "silence": "Their answer is overdue and they have not replied.",
    "extension": "They gave themselves more time.",
    "withheld": "They held back some records.",
    "partial": "They answered some of our asks. We could not tell about the rest.",
    "no_records": "They said they have no records for some of our asks.",
    "answered": "They answered every ask.",
    "waiting": "We are waiting for their answer.",
}
GROUP_WORDS = (("produced", "They sent records for %s."), ("withheld", "They held back records for %s."),
               ("audit_no_records", "They said they have no records for %s (logs or audits)."),
               ("other_no_records", "They said they have no records for %s."),
               # Not proof of no answer: unrated, not found in the text read, or mixed signals (yes and no).
               ("not_addressed", "We could not tell from their reply whether they answered %s."))
# These states only sum up the ask lines, so the ask lines say it instead.
_SUMMED = frozenset({"withheld", "partial", "no_records", "answered"})
FLAG_WORDS = {
    "open_tier1": "At least one main ask is still open.",
    "audit_items_no_records": "They said they have no logs or audit records.",
    "extension_limit_exceeded": "Their extra time adds up to more than 14 days, by our count.",
    "items_not_rated": "Their reply has not been checked ask by ask yet.",
    "register_issues": "Our list of requests has a question about this one.",
    followup_state.IDENTITY_HOLD: "Two requests in our list share a request number, so their replies are not read.",
}
PATTERN_WORDS = {
    "blanket_denial": "challenge their refusal to release records",
    "audit_no_documents": "ask again for the logs and audit records they say do not exist",
    "no_records": "ask how they searched for the records they say do not exist",
    "partial_production": "ask for the records they have not sent yet",
    "closed_new_request": "send a new request, because they closed this one",
    "silence": "remind them that their answer is overdue",
    "extension": "ask when the records will come",
    "records_contradict_policy": "point out that what they sent does not match their own policy",
    "vague_answer": "ask them for a clear answer",
}


def _asks(numbers):
    words = [str(n) for n in numbers]
    return ("ask " if len(words) == 1 else "asks ") + (
        words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1])


def plain(reading, agency_key, request_id, *, ledger_request_id=None, draft_run_id=None):
    """The reading for one request as short plain sentences, or None when there is none to read (missing, not in
    this copy, unreadable or no row): the caller then shows no claim at all. Ids, run names and codes stay in
    ``render``, for the Technical details box."""
    state = reading.get("state") if type(reading) is dict else None
    row = find(reading, agency_key, request_id, ledger_request_id) if state == "ok" else None
    if row is None:
        return None
    out = []
    if row["state_source"] == "ok":
        lines = [words % _asks(row["item_needs"][group]) for group, words in GROUP_WORDS if row["item_needs"][group]]
        if row["display_state"] in STATE_WORDS and not (lines and row["display_state"] in _SUMMED):
            out.append(STATE_WORDS[row["display_state"]])
        out += lines
        out += [FLAG_WORDS[f] for f in row["flags"] if f in FLAG_WORDS
                and not (f == "audit_items_no_records" and row["item_needs"]["audit_no_records"])  # said above
                and not (f == "register_issues" and followup_state.IDENTITY_HOLD in row["flags"])]
    else:
        out.append(FLAG_WORDS["items_not_rated"])
    if row["route_source"] == "ok" and row["pattern"] in PATTERN_WORDS:
        out.append("Likely next letter: %s." % PATTERN_WORDS[row["pattern"]])
    if draft_run_id and draft_run_id != reading["run_id"]:
        out.append("This letter was written from an older update of our records.")
    return out
