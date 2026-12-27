"""Private read-only follow-up routing leads; never drafts or sends a letter."""
import argparse
import csv
import hashlib
import io
import json
import re
import sys
from functools import cache, partial
from operator import call
from typing import cast

from . import approval_queue, followup_clock, followup_findings, followup_state
from .intake.folder import secure_open
from .ledger.store import checked_path
from .outcomes import timeline

CANDIDATES = (("blanket_denial", "withheld"), ("audit_no_documents", "audit_no_records"),
              ("no_records", "other_no_records"), ("partial_production", "not_addressed"))
COVERERS = {"appeal-denial": "withheld", "followup-missing-records": "not_addressed"}
READY = "ready now; no statutory wait"
CLOCK = "on our records; not a legal finding"
EXTENSION = "the extension exceeds the 14-day limit on our records; not a legal finding"


def _rule(state, flags, kinds, opened):
    conditions = (state == "closed" and "open_tier1" in flags, state == "closed",
                  state == "clarification", "fee-reply" in kinds, state == "silence",
                  "extension_limit_exceeded" in flags, state == "extension",
                  state in ("withheld", "no_records", "partial") and bool(opened),
                  state in ("answered", "waiting") or not opened, state == "unknown")
    return next((n for n, match in enumerate(conditions, 1) if match), 10)


def _mapped(q, asks, need):
    evidence = q.get("evidence") or {}
    ident = evidence.get("item_id")
    if not ident:
        return None
    candidates = [a for a in asks if followup_state._number(a) in need]
    for ask in candidates:
        sources = {e.get("item_id") for e in ask.get("evidence", [])}
        if ident in sources and sources != {ident}:
            return None
    if q["kind"] == "appeal-denial":
        mapped = []
        for ask in candidates:
            entries = ask.get("evidence") or []
            sources = {e.get("item_id") for e in entries}
            if ident in sources:
                if sources != {ident} or ask.get("rating") not in ("withheld", "exemption_cited"):
                    return None
                mapped.append(followup_state._number(ask))
        return mapped or None
    gaps = [f for f in evidence.get("findings", []) if f.get("rating") == "gap"]
    mapped = set()
    for gap in gaps:
        if gap.get("page") is None or not gap.get("quote"):
            return None
        matches = [a for a in candidates if any(
            (e.get("item_id"), e.get("page"), e.get("quote")) ==
            (ident, gap["page"], gap["quote"]) for e in a.get("evidence", []))]
        if not matches or any(any(e.get("item_id") != ident for e in a.get("evidence", [])) for a in matches):
            return None
        mapped.update(followup_state._number(a) for a in matches)
    return sorted(mapped) if gaps else None


def _coverage(needs, queue, items, table, unresolved=()):
    by_id = {q["id"]: q for q in queue}
    overrides = {}
    for line in table:
        qid = line.get("queue_id")
        q = by_id.get(qid)
        raw = line.get("ask_numbers", "")
        if (qid in overrides or q is None or q.get("kind") not in COVERERS
                or not str(line.get("confirmed_by") or "").strip()):
            return [], [], "coverage_table_invalid"
        if raw == "none":
            numbers = []
        elif isinstance(raw, str) and re.fullmatch(r"[1-9][0-9]*(?:,[1-9][0-9]*)*", raw):
            tokens = raw.split(",")
            eligible = {str(n): n for n in needs.get(COVERERS[q["kind"]], [])}
            if len(tokens) != len(set(tokens)) or any(token not in eligible for token in tokens):
                return [], [], "coverage_table_invalid"
            numbers = [eligible[token] for token in tokens]
        else:
            return [], [], "coverage_table_invalid"
        overrides[qid] = numbers
    covered, unknown, used = [], list(unresolved), set()
    patterns = dict((key, pattern) for pattern, key in CANDIDATES)
    for qid, q in sorted(by_id.items()):
        key = COVERERS.get(q.get("kind"))
        if key is None:
            continue
        numbers = overrides[qid] if qid in overrides else _mapped(q, (items or {}).get("asks", []), needs.get(key, []))
        if numbers is None or used.intersection(numbers):
            unknown.append(qid)  # Overlapping coverers cannot satisfy the exactly-once invariant.
            continue
        used.update(numbers)
        covered.append({"pattern": patterns[key], "queue_id": qid, "items": sorted(numbers),
                        "basis": "operator_table" if qid in overrides else "item_evidence"})
    return covered, sorted(unknown), "coverage_unreconciled" if unknown else None


def _route_reviewed_contradiction(out, state_row, findings, as_of, items=None):
    """After rules 1-7 and before the residual rules: route one reviewed, signed contradiction (FLK-REC-2).

    `findings` are caller-validated descriptors (followup_findings); an unreviewed, rejected or signature-refused
    finding is never among them. Returns True when `out` was set (routed or manual), else leaves it untouched.
    """
    if state_row["state"] == "unknown" or not findings:
        return False
    if any(not f.get("valid") for f in findings):
        out.update(handled_by="manual", reason="contradiction_evidence_unavailable")
        return True
    asks = (items or {}).get("asks", [])
    eligible = [f for f in findings if any(
        a.get("rating") == "answered" and any(e.get("item_id") in f["item_ids"] for e in a.get("evidence") or [])
        for a in asks)]
    if not eligible:
        return False
    if len(eligible) > 1:
        out.update(handled_by="manual", reason="contradiction_findings_ambiguous")
        return True
    out.update(pattern="records_contradict_policy", vehicle="reply_in_thread", handled_by="engine", planned_date=as_of,
               date_basis=READY, reason="reviewed_contradiction", finding=followup_findings.locator(eligible[0]))
    return True


# FLK-REC-4: evidence-bound vague answers. The detector only sees what the agency wrote in the quoted sentence.
_NUMBERED_CITE = re.compile(
    r"§\s*\d|\b(?:Gov(?:ernment|\.)?\.?\s+)?Code\s+(?:§\s*|sec(?:tion|\.)\s*)?\d{3,}|\bsection\s+\d{3,}"
    r"|\b79\d{2}\.\d{3}\b|\b6254\b", re.I)
_ITEM_REF = re.compile(r"\b(?:request\s+)?items?\s*(?:#|no\.?|number)?\s*\d|(?<![\w§])#\s*\d|^\s*(?:\(\d{1,3}\)|\d{1,3}[.)])\s",
                       re.I | re.M)
_HEX64 = re.compile(r"[0-9a-f]{64}")
VAGUE = "vague_answer"


def has_numbered_citation(text):
    return isinstance(text, str) and _NUMBERED_CITE.search(text) is not None


def explicit_item_reference(text):
    """True when the agency's own words name an item (`item 2`, `items 1 and 3`, `#1`, a `1.` list marker)."""
    return isinstance(text, str) and _ITEM_REF.search(text) is not None


def quote_digest(quote):
    return hashlib.sha256(quote.encode("utf-8")).hexdigest()


def _vague_candidate(entry):
    """-> (kind, locator): kind is 'item_level', 'eligible' or None (no usable cited denial)."""
    words = entry.get("agency_words")
    if entry.get("kind") not in ("denied_whole", "withheld", "exemption_cited") or not isinstance(words, dict):
        return None, None
    quote, page, sha = words.get("quote"), words.get("page"), words.get("doc_sha256")
    cited = [t for t in (entry.get("agency_citation") or {}).get("text") or [] if has_numbered_citation(t)]
    if (not isinstance(quote, str) or not quote.strip() or len(quote) >= 400 or type(page) is not int or page < 1
            or not isinstance(sha, str) or not _HEX64.fullmatch(sha) or not cited or not has_numbered_citation(quote)):
        return None, None
    if explicit_item_reference(quote):
        return "item_level", None
    return "eligible", {"denial_id": entry["id"], "page": page, "doc_sha256": sha, "quote_sha256": quote_digest(quote)}


def _route_vague_answer(out, state_row, queue, items, coverage_rows, denial_entries, as_of, opened, needs, unresolved):
    """Between the fee/clarification rules and silence/extension: a cited denial the agency did not tie to items.

    Returns True when `out` was set (routed or manual). Item-level or uncited denials leave `out` untouched.
    """
    kinds, locators = [], {}
    for entry in denial_entries or ():
        kind, locator = _vague_candidate(entry)
        kinds.append(kind)
        if locator:
            locators[tuple(sorted(locator.items()))] = locator
    if "item_level" in kinds or not locators or not opened:
        return False
    if len(locators) > 1:
        out.update(handled_by="manual", reason="vague_answer_evidence_ambiguous", planned_date=as_of)
        return True
    covered, unknown, error = _coverage(needs, queue, items, coverage_rows, unresolved)
    if error:
        out.update(handled_by="manual", reason=error, unreconciled=unknown)
        return True
    done = {n for row in covered for n in row["items"]}
    residual = sorted(set(opened) - done)
    if not residual:
        return False
    out.update(pattern=VAGUE, vehicle="reply_in_thread", handled_by="engine", planned_date=as_of, date_basis=READY,
               asks_for=residual, covered=covered, vague_answer_evidence=list(locators.values()),
               reason="vague_answer; cited denial not tied to items (machine reading, not a finding)")
    return True


def route(state_row, clock_row, queue_rows, as_of, *, items=None, coverage_rows=(), reviewed_findings=(),
          denial_entries=(), unresolved=(), identity_hold=False):
    """Pure first-match routing. Inputs and private evidence text are never modified."""
    if timeline._day(as_of) is None:
        raise ValueError("followup_route_as_of")
    needs = state_row.get("item_needs") or {}
    opened = sorted({n for _, key in CANDIDATES for n in needs.get(key, [])})
    queue = [q for q in queue_rows if q.get("status") in ("pending", "approved")]
    if len({q["id"] for q in queue}) != len(queue):
        raise ValueError("followup_route_duplicate_queue")
    kinds = {q.get("kind") for q in queue}
    number = _rule(state_row["state"], state_row.get("flags", []), kinds, opened)
    out = dict(pattern=None, extra_patterns=[], asks_for=[], covered=[], unreconciled=[],
               vehicle=None, handled_by="none", planned_date=None, date_basis=None,
               reason=f"rule {number}; records_contradict_policy and vague_answer require a reviewed finding")
    if identity_hold:
        # An unplaced draft cannot cover any request, even with a coverage-table override.
        return dict(out, handled_by="manual", unreconciled=sorted(unresolved),
                    reason="coverage_unreconciled" if unresolved else followup_state.IDENTITY_HOLD)
    if (number in (5, 6, 7, 8, 9) or (number == 10 and "register_issues" not in state_row.get("flags", []))) \
            and _route_vague_answer(out, state_row, queue, items, coverage_rows, denial_entries, as_of, opened, needs,
                                    unresolved):
        return out
    if number in (8, 9) and _route_reviewed_contradiction(out, state_row, reviewed_findings, as_of, items):
        return out
    if number == 1:
        out.update(pattern="closed_new_request", vehicle="new_request", handled_by="engine", planned_date=as_of)
        if needs.get("audit_no_records"):
            out["extra_patterns"] = ["audit_no_documents"]
    elif number == 3:
        out.update(handled_by="manual", planned_date=as_of)
    elif number == 4:
        out.update(handled_by="received_items")
    elif number == 5:
        dates = [f["due_date"] for f in clock_row.get("followup_due", [])]
        out.update(pattern="silence", vehicle="reply_in_thread", handled_by="followup_clock",
                   planned_date=clock_row.get("notice_due") or min(dates, default=None), date_basis=CLOCK)
    elif number == 6:
        out.update(pattern="extension", vehicle="reply_in_thread", planned_date=as_of, date_basis=EXTENSION,
                   handled_by="received_items" if "reply-extension" in kinds else "engine")
    elif number == 7:
        out["planned_date"] = (clock_row.get("promised") or {}).get("date") or clock_row.get("extended_due")
    elif number == 8:
        covered, unknown, error = _coverage(needs, queue, items, coverage_rows, unresolved)
        if error:
            out.update(handled_by="manual", reason=error, unreconciled=unknown)
            return out
        out["covered"] = covered
        done = {n for row in covered for n in row["items"]}
        residual = [p for p, key in CANDIDATES if set(needs.get(key, [])) - done]
        out.update(vehicle="reply_in_thread", handled_by="engine" if residual else "received_items", planned_date=as_of)
        if residual:
            out.update(pattern=residual[0], extra_patterns=residual[1:], asks_for=sorted(set(opened) - done))
    elif number == 10:
        out.update(handled_by="manual")
    if number == 1:
        out["asks_for"] = opened or sorted((state_row.get("evidence") or {}).get("item_numbers", []))
    elif number == 6:
        out["asks_for"] = opened  # every ask produced: nothing to re-ask, so []
    if out["handled_by"] == "engine" and out["date_basis"] is None:
        out["date_basis"] = READY
    return out


AGENCY_FILE_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
# An agency key that cannot name a per-agency file (e.g. a display-name key with spaces or ':') has no coverage
# table and no agency-asks file: its engine routes go to a person instead of failing every other agency's route.
AGENCY_KEY_NOT_FILE_SAFE = "agency_key_not_file_safe"


def _file_safe(agency):
    return isinstance(agency, str) and AGENCY_FILE_KEY.fullmatch(agency) is not None


def _table(project, agency):
    if not _file_safe(agency):
        raise ValueError("followup_route_agency")
    path = checked_path(str(project / "followup-coverage" / (agency + ".tsv")), existing=False)
    try:
        with secure_open(path) as stream:
            raw = stream.read(1024 * 1024 + 1)
    except FileNotFoundError:
        return []
    if len(raw) > 1024 * 1024:
        raise ValueError("followup_route_table_size")
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8")), delimiter="\t")
    if reader.fieldnames != ["queue_id", "ask_numbers", "confirmed_by", "note"]:
        raise ValueError("followup_route_table_columns")
    rows = list(reader)
    if any(None in r or any(v is None for v in r.values()) for r in rows):
        raise ValueError("followup_route_table_shape")
    return rows


def same_run_denials(project, run_id, ask):
    """Same-run denial-log entries by (agency_key, request_id); unavailable or invalid evidence is simply absent."""
    from . import denial_log  # deferred: denial_log imports this module
    report = denial_log.load(project, run_id, ask=ask)
    if (not isinstance(report, dict) or report.get("state") != "available" or report.get("run_id") != run_id
            or report.get("schema") != "records-denial-log-v1"):
        return {}
    out = {}
    for entry in report.get("entries", []):
        out.setdefault((entry.get("agency_key"), entry.get("request_id")), []).append(entry)
    return out


def _register_identities(register):
    """Index both exact references so an alias cannot hide another request's public ID."""
    identities = {}
    for row in register["requests"]:
        key = followup_state._request_key(row)
        for alias in timeline.request_aliases(row):
            identities.setdefault(alias, []).append(key)  # Two rows can have the same public key.
    return identities


def route_run(project, run_id, *, analysis_root=None, findings=None, ask=None):
    """`findings` (already loaded by the caller) wins over `analysis_root`; neither means the legacy routes.
    `ask`: the caller's `cache(call)`, one read of each input for the whole step."""
    ask = ask or cache(call)
    if findings is None and analysis_root is not None:
        findings = followup_findings.load_reviewed_contradictions(project, run_id, analysis_root, ask)
    states = cast(dict, ask(followup_state.classify_run, project, run_id, ask))
    project = followup_state.received_items._safe_dir(project)
    root = project / "run-outputs" / run_id
    register = followup_clock.read_register(project, run_id, partial(ask, followup_state.response_items._read_bytes))
    if register is None or register["as_of"] != states["as_of"]:
        raise ValueError("followup_route_register")
    identities = _register_identities(register)
    identity_holds = {key for owners in identities.values() if len(owners) > 1 for key in owners}
    queue = cast(list[dict], ask(approval_queue.load_queue, project))
    report = ask(followup_state._read, root / "outcomes" / "timeline.json")
    unique = dict(register, requests=[row for row in register["requests"]
                                      if followup_state._request_key(row) not in identity_holds])
    clocks = followup_state._index(followup_clock.clock_table(
        unique, ask(followup_clock.load_settings, project), queue, report, as_of=states["as_of"]))
    try:
        ratings = cast(dict, ask(followup_state._read, root / "outcomes" / "response-items.json"))
    except FileNotFoundError:
        ratings = {"requests": []}
    by_items = followup_state._index(ratings["requests"], omit=identity_holds)
    tables = {r["agency_key"]: _table(project, r["agency_key"]) if _file_safe(r["agency_key"]) else []
              for r in states["requests"]}
    denials = same_run_denials(project, run_id, ask)
    rows = []
    for state in states["requests"]:
        key = (state["agency_key"], state["request_id"])
        matching, other_ids, unresolved = [], set(), set()
        for q in queue:
            if q["agency_id"] != key[0]:
                continue
            ref = q["request_id"]
            owners = identities.get((key[0], ref), ())
            if owners == [key] and key not in identity_holds:
                matching.append(q)
            elif key in owners or ref == key[1]:
                if q.get("kind") in COVERERS and q.get("status") in ("pending", "approved"):
                    unresolved.add(q["id"])
            elif owners:
                other_ids.add(q["id"])
        # Leave unassigned table entries visible to existing fail-closed validation.
        table = [r for r in tables[key[0]] if r["queue_id"] not in other_ids]
        routed = route(state, clocks.get(key, {}), matching, states["as_of"],
                       items=by_items.get(key), coverage_rows=table,
                       reviewed_findings=followup_findings.for_request(findings, *key),
                       denial_entries=denials.get(key, ()), unresolved=unresolved, identity_hold=key in identity_holds)
        if routed["handled_by"] == "engine" and not _file_safe(key[0]):
            routed.update(handled_by="manual", reason=AGENCY_KEY_NOT_FILE_SAFE, asks_for=[], covered=[])
        rows.append({"agency_key": key[0], "request_id": key[1], "review_required": True, **routed})
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--analysis-root", help="explicit analysis root holding signed finding reviews (default: none)")
    args = parser.parse_args()
    try:
        rows = route_run(args.project, args.run_id, analysis_root=args.analysis_root)
    except followup_findings.FindingsUnavailable as exc:
        print(exc.args[0], file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, TypeError, AttributeError, approval_queue.ApprovalQueueError):
        print("followup_route_invalid_input", file=sys.stderr)
        return 2
    for row in rows:
        print(json.dumps(row, sort_keys=True))
    return 0
