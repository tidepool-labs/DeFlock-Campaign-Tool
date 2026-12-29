"""Draft engine-routed follow-ups into the signed approval queue; never sends."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import re
import sys
from functools import cache, partial
from operator import call
from typing import cast

from . import approval_queue as aq, campaign_config, case_builder, followup_advisories, followup_clock, followup_drafter
from . import ask_gate, followup_findings
from . import followup_route, followup_state as fs, mail_drafts, playbook
from .outcomes import received_items, timeline

KIND = "followup-playbook"


def _receipt_instant(value):
    """Parse a bounded aware receipt without changing its evidence spelling."""
    if not isinstance(value, str) or not 1 <= len(value) <= 64:
        raise ValueError("source_message_date_invalid")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("source_message_date_invalid")
    return parsed.astimezone(timezone.utc)


def _reply_refs(key, history, ratings, original, ambiguous):
    """Expand the exact public reference only with an agreed, uniquely owned pair."""
    present = [row["ledger_request_id"] for row in (history, ratings, original)
               if row.get("ledger_request_id") is not None]
    if any(not isinstance(ref, str) or not ref for ref in present):
        return ()
    if len(set(present)) > 1 or key in ambiguous or any((key[0], ref) in ambiguous for ref in present):
        return ()
    return (key[1], present[0]) if len(present) == 3 else (key[1],)


def _thread(project, route, items, *, refs=None):
    vehicle = route["vehicle"]
    if vehicle == "new_request":
        return None, "new request: no thread; recipient filled by G", None
    if vehicle != "reply_in_thread":
        raise ValueError("vehicle_unknown")
    if refs is None:
        refs = (route["request_id"],)
    candidates = []
    for row in items:
        if row.get("agency_id") != route["agency_key"] or row.get("request_id") not in refs:
            continue
        filing = row.get("filing")
        if isinstance(filing, dict) and filing.get("kind") == "sent":
            continue
        candidates.append(row)
    if not any(r.get("received_at") is not None for r in candidates):
        return None, None, "no_source_message"
    # All eligible receipts must be orderable before we can name the latest.
    try:
        dated = [(_receipt_instant(r.get("received_at")), r) for r in candidates]
    except (ValueError, OverflowError):
        return None, None, "source_message_date_invalid"
    latest = max(instant for instant, _ in dated)
    sources = [r for instant, r in dated if instant == latest]
    if len(sources) != 1:
        return None, None, "ambiguous_source_message"
    ident = sources[0].get("item_id")
    if not isinstance(ident, str) or not re.fullmatch(r"[0-9a-f]{64}", ident):
        return None, None, "thread_not_found"
    thread, reason = mail_drafts.find_thread(project, ident)
    if thread is None or reason:
        return None, None, reason or "thread_not_found"
    return ident, "replies to the latest agency message on this request received " + sources[0]["received_at"], None


def _identity(route, state, ratings, thread_id, vague=None):
    # Queue lifecycle events are effects, not new agency evidence (avoid self-triggering).
    ids = {k + ":" + str(v) for e in state["evidence"]["events"]
           for k, v in e["ids"].items() if k != "draft_id"}
    for ask in ratings.get("asks", []):
        for e in ask.get("evidence", []):
            ids.update(str(e[k]) for k in ("item_id", "finding_id", "event_id") if e.get(k))
    identity = [route[k] for k in ("agency_key", "request_id", "pattern", "extra_patterns", "asks_for")]
    identity += [thread_id, sorted(ids), state["state"], sorted(state["flags"])]
    if route.get("finding"):  # contradiction rows only: legacy identity serialization is unchanged
        identity += [[route["finding"][k] for k in ("finding_id", "finding_sha256", "evidence_sha256")]]
    if vague:  # vague_answer rows only: changed source evidence or law wording is a new draft, never a collision
        law = vague["law_package"]
        identity += [[sorted([e["denial_id"], e["page"], e["doc_sha256"], followup_route.quote_digest(e["quote"])]
                             for e in vague["entries"]),
                      [law["package"], law["rule_id"], law["package_sha256"],
                       hashlib.sha256(json.dumps([law["citation"], law["duty"], law["review"], law["status"]],
                                                 ensure_ascii=False).encode()).hexdigest()]]]
    raw = json.dumps(identity, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "route:" + hashlib.sha256(raw.encode()).hexdigest()[:32]


def run(project, run_id, *, apply=False, as_of=None, analysis_root=None):
    # One load per invocation: the same inputs serve the route and the case (never a second, different read).
    ask = cache(call)
    findings = None
    if analysis_root is not None:
        findings = followup_findings.load_reviewed_contradictions(project, run_id, analysis_root, ask)
    routes = followup_route.route_run(project, run_id, findings=findings, ask=ask)
    states = cast(dict, ask(fs.classify_run, project, run_id, ask))
    if as_of is not None and as_of != states["as_of"]:
        raise ValueError("followup_engine_as_of_stale")
    project = received_items._safe_dir(project)
    root = project / "run-outputs" / run_id / "outcomes"
    holds = fs._held_keys(states)
    report = cast(dict, ask(fs._read, root / "timeline.json"))
    requests = fs._index(report["requests"], omit=holds)
    ratings = cast(dict, ask(fs._read, root / "response-items.json"))
    if ratings.get("schema") != fs.response_items.SCHEMA or ratings.get("run_id") != run_id:
        raise ValueError("followup_engine_ratings_stale")
    by_items = fs._index(ratings["requests"], omit=holds)
    by_state = fs._index(states["requests"], omit=holds)
    # classify_run already verified the binding. Use the same cached register bytes
    # as the route; a legacy timeline without a binding cannot authorize an alias.
    originals = {}
    if "register_sha256" in report:
        register = followup_clock.read_register(project, run_id, partial(ask, fs.response_items._read_bytes))
        originals = fs._index(register["requests"], omit=holds)
    ambiguous = (timeline.ambiguous_request_aliases(report["requests"])
                 | timeline.ambiguous_request_aliases(ratings["requests"]))
    try:
        received = ask(fs._read, root / "received-items.json")
    except FileNotFoundError:
        received = {"schema": received_items.SCHEMA, "run_id": run_id, "items": []}
    if received.get("schema") != received_items.SCHEMA or received.get("run_id") != run_id:
        raise ValueError("followup_engine_received_stale")
    settings = ask(followup_clock.load_settings, project)
    signoff = None  # read only when a letter is drafted; an invalid campaign.json then refuses, never defaults
    existing = {r["id"] for r in ask(aq.load_queue, project)}
    summary = dict(queued=0, would_queue=0, autonomy_off=0, duplicate=0, no_open_asks=0,
                   provenance_unresolved=0, by_pattern=Counter(), by_handled_by=Counter(),
                   manual_reasons=Counter(), manual=[])
    planned = []  # Validate all inputs and render before the first queue write.
    book = playbook.load()
    brief = ask_gate.drafting_data(project)
    for route in routes:
        summary["by_pattern"][route["pattern"] or "none"] += 1
        summary["by_handled_by"][route["handled_by"]] += 1
        key = (route["agency_key"], route["request_id"])
        if route["handled_by"] == "manual":
            summary["manual_reasons"][route["reason"]] += 1
            summary["manual"].append(dict(agency_id=key[0], request_id=key[1],
                                          reason=route["reason"], unreconciled=route["unreconciled"]))
        if route["handled_by"] != "engine":
            continue
        if followup_clock._setting(settings, key[0])["autonomy"] != "draft":
            summary["autonomy_off"] += 1
            continue
        refs = None
        if route["vehicle"] == "reply_in_thread":
            refs = _reply_refs(key, requests[key], by_items[key], originals.get(key, {}), ambiguous)
        if refs == ():
            thread_id, basis, reason = None, None, fs.IDENTITY_HOLD
        else:
            thread_id, basis, reason = _thread(project, route, received["items"], refs=refs)
        if reason:
            summary["provenance_unresolved"] += 1
            summary["manual_reasons"][reason] += 1
            summary["manual"].append(dict(agency_id=key[0], request_id=key[1], reason=reason, unreconciled=[]))
            continue
        state, items = by_state[key], by_items[key]
        vague = case_builder.vague_context(project, run_id, route, ask) if route["pattern"] == "vague_answer" else None
        ident = _identity(route, state, items, thread_id, vague)
        qid = aq.draft_id(ident, KIND)
        if qid in existing:
            summary["duplicate"] += 1
            continue
        if not route["asks_for"] and not route.get("finding"):
            summary["no_open_asks"] += 1
            continue
        descriptor = None
        if route.get("finding"):  # the exact descriptor the route chose; a mismatch refuses before any write
            descriptor = next((d for d in findings or () if followup_findings.locator(d) == route["finding"]
                               and (d["agency_key"], d["request_id"]) == key), None)
        try:
            prior = case_builder._ask_rows(project, key[0], brief)
        except case_builder.CaseError as error:
            if error.code != "ask_history_incomplete":
                raise
            summary["manual_reasons"][error.code] += 1
            summary["manual"].append(dict(agency_id=key[0], request_id=key[1], reason=error.code, unreconciled=[]))
            continue
        case = case_builder.build(route, requests[key], items, asks_rows=prior, finding=descriptor, vague=vague)
        signoff = signoff or campaign_config.load(project).signoff
        draft = followup_drafter.draft(book, case, (), signoff=signoff)  # No policy section is selected implicitly.
        if not draft["open_asks"]:
            summary["no_open_asks"] += 1
            continue
        numbers = {a["number"] for a in draft["open_asks"]}
        topics = [a["text"] for a in case["asks"] if a["number"] in numbers]
        if not ask_gate.automatic(brief, key[0], draft["body"], topics=topics):
            summary["manual_reasons"]["ask_scope_required"] += 1
            summary["manual"].append(dict(agency_id=key[0], request_id=key[1], reason="ask_scope_required", unreconciled=[]))
            continue
        evidence = {k: route[k] for k in ("pattern", "extra_patterns", "asks_for", "covered", "vehicle", "date_basis")}
        evidence.update(source="followup_engine", state=state["state"], flags=state["flags"],
                        thread_item_id=thread_id, thread_basis=basis, planned_send_date=route["planned_date"],
                        draft_status=draft["status"], lint_hits=len(draft["banned_phrases"]["hits"]),
                        unfilled=len(draft["unfilled"]))
        advice = followup_advisories.notes(draft["body"])  # Advice only: stored beside the letter, never edits it.
        if advice:
            evidence["limits"] = advice
        if route.get("finding"):
            evidence["finding"] = route["finding"]
        if vague:  # structured evidence only; neither the quote nor the agency citation is in the letter body
            evidence["vague_answer"] = {"entries": vague["entries"], "law_package": vague["law_package"]}
        planned.append(dict(item_id=ident, kind=KIND, agency_id=key[0], request_id=key[1],
                            body=draft["body"], evidence=evidence, source_run_id=run_id))
        existing.add(qid)
    for draft in planned:
        if apply:
            added = aq.add_draft(project, **draft, new_only=True)  # another run may have queued it since we read
            summary["queued" if added else "duplicate"] += 1
        else:
            summary["would_queue"] += 1
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--analysis-root", help="explicit analysis root holding signed finding reviews (default: none)")
    args = parser.parse_args()
    try:
        summary = run(args.project, args.run_id, apply=args.apply, analysis_root=args.analysis_root)
    except followup_findings.FindingsUnavailable as exc:
        print(exc.args[0], file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, TypeError, AttributeError, aq.ApprovalQueueError, playbook.PlaybookError):
        print("followup_engine_invalid_input", file=sys.stderr)
        return 2
    print(json.dumps(summary, sort_keys=True))
    return 0
