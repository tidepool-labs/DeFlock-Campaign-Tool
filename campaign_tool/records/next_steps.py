"""Recommended next steps for a run's gap proposals: a social post draft, a site-update diff and a follow-up probe.

Reads one run's ``outcomes/gap-proposals.json`` (REC-AUTO-9) and the campaign's ``content/agencies.json`` and queues
PENDING drafts in the approval queue (REC-AUTO-4). Wording is fixed templates only; no model is called. This code
never sends, posts or edits the live site: it writes nothing but approval-queue rows and never touches content/,
public/ or kit/. Approving a row (in the admin panel) records a decision only.
"""
import argparse
import difflib
import hashlib
import json
import os
import re
import stat
import sys
from pathlib import Path

from .. import content, legal_claims, privacy_patterns
from . import approval_queue, draft_templates

# platform: (limit, character rule, link length or None = the link's own length)
PLATFORMS = {"x": (280, "weighted", 23), "bluesky": (300, "codepoints", None), "mastodon": (500, "codepoints", 23)}
_LINK = re.compile(r"https?://\S+")
_LIGHT = ((0, 4351), (8192, 8205), (8208, 8223), (8242, 8247))  # X weighs these code points 1, all others 2


def post_length(text, platform):
    """Length of ``text`` by ``platform``'s own count (links fixed or full; X weighted)."""
    _, rule, link_length = PLATFORMS[platform]
    links = _LINK.findall(text)
    rest = "".join(_LINK.split(text))
    weight = len(rest) if rule == "codepoints" else sum(
        1 if any(low <= ord(c) <= high for low, high in _LIGHT) else 2 for c in rest)
    return weight + sum(link_length or len(link) for link in links)


SCHEMA = "records-gap-proposals-v1"
KINDS = draft_templates.NEXT_STEP_KINDS
SOCIAL, SITE, PROBE = KINDS
MAX_INPUT = 64 * 1024 * 1024
ELIGIBLE = ("high", "medium")
AGENCY_WIDE = "agency-wide"  # the queue needs a non-empty request id; a null request is stored under this label
RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
LABELS = {"sharing": "data sharing", "immigration": "immigration-related access", "stated_date": "promised response dates",
          "request_id": "which request an item answers", "received_at": "dates of receipt"}
# One entry per (type, detector_or_field): the record to ask for, the policy clause or rule the answer would test, and (misuse
# leads only) the window to use when the proposal carries no dates. "tests" completes "This would show whether ...";
# a misuse lead ends "is consistent with <cite>" so it reads as a question about the policy, never a claim about the agency.
ASKS = {
    ("misuse_lead", "sharing"): {
        "record": "the ALPR data-sharing agreements in effect and the audit log entries for searches made by or on behalf of "
                  "agencies outside California",
        "window": "the period covered by the record on page {page}",
        "tests": "the sharing described on page {page} is consistent with", "consistent": True},
    ("misuse_lead", "immigration"): {
        "record": "the audit log entries and any records of access to or sharing of ALPR data for immigration-related purposes",
        "window": "the period covered by the record on page {page}",
        "tests": "the access or sharing described on page {page} is consistent with", "consistent": True},
    ("promised_not_received", None): {
        "record": "the further response or records the agency stated on page {page} it would provide",
        "tests": "the response promised on page {page} has been provided within the time the cited section allows"},
    ("deadline_passed_no_answer", None): {
        "record": "the agency's determination on this request, or the date it will issue one",
        "tests": "a determination was issued within the time the cited section allows"},
    ("exemption_without_citation", None): {
        "record": "the provision or exemption the agency relies on for the denial on page {page}",
        "tests": "the denial on page {page} names the provision it relies on, as the cited section contemplates"},
    ("fee_review", None): {
        "record": "the basis and an itemization of the fee stated on page {page}",
        "tests": "the fee on page {page} is limited to the direct cost of duplication"},
    ("missing_field", "request_id"): {
        "record": "confirmation of which request the item on page {page} answers",
        "tests": "the item on page {page} can be matched to the request it answers under the cited section"},
    ("missing_field", "received_at"): {
        "record": "the date the item on page {page} was received",
        "tests": "the receipt date of the item on page {page} can be set against the response time the cited section allows"},
}
GAP_ASK = {"record": "the current ALPR usage and privacy policy section governing {label}, and any records showing how it "
                     "was applied",
           "tests": "the material received on {label} meets the policy section or comparison point cited"}
CLAIM_FALLBACK = "the agency's ALPR usage and privacy policy"
MAX_FIELD = 120


class NextStepsError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _canon(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _read(path, code):
    """Bounded no-follow regular-file read; None when absent."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError:
        raise NextStepsError(code) from None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_INPUT:
            raise NextStepsError(code)
        return stream.read(MAX_INPUT + 1)


def _unique_members(pairs):
    """Refuse a repeated decoded member name (escaped spellings included) rather than keep the last."""
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate member")
        obj[key] = value
    return obj


def _json(raw, code):
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_members)
    except (ValueError, UnicodeError, RecursionError):
        raise NextStepsError(code) from None


def _item_id(kind, agency, request, ids, extra=None):
    material = ["records-next-step-v1", kind, agency, request, sorted(ids)] + ([extra] if extra else [])
    return hashlib.sha256(_canon(material).encode()).hexdigest()


def _label(proposal):
    field = proposal.get("detector_or_field")
    return LABELS.get(field) or (str(field).replace("_", " ") if field else "document comparison points")


def _evidence(group, why):
    return {"wording": "template", "why": why, "proposals": [
        {k: p.get(k) for k in ("proposal_id", "item_id", "page", "quote", "type", "confidence")} for p in group]}


def _social_text(name, group, base_url, arrived=True):
    n = len(group)
    labels = sorted({_label(p) for p in group})
    ids = sorted({p["item_id"][:12] for p in group if p.get("item_id")})
    noun = "question" if n == 1 else "questions"
    tail = f" {base_url}" if base_url else ""
    variants = []
    for with_labels in (True, False):
        for with_ids in (True, False):
            about = f" about {', '.join(labels)}" if with_labels and labels else ""
            rec = f" Source record: {', '.join(ids[:2])}." if with_ids and ids else ""
            if arrived:
                variants.append(f"{name}: we received records in response to our public records requests and are reviewing "
                                f"{n} {noun}{about} against the agency's ALPR policy and state law.{rec}{tail}")
            else:  # no records in hand: say only that we are following up on an open request
                variants.append(f"{name}: we are following up on our public records requests and have {n} open {noun}{about} "
                                f"for the agency.{rec}{tail}")
    return variants


def _social(name, group, base_url, arrived=True):
    """-> (text|None, diagnostic|None). Longer variants are tried first; a variant that trips the privacy lint is skipped."""
    refused = None
    for text in _social_text(name, group, base_url, arrived):
        if post_length(text, "x") > 280:
            continue
        found = privacy_patterns.categories(text)
        if found:
            refused = found
            continue
        if legal_claims.legal_claims(text):
            return None, "social_legal_claim_flagged"
        return text, None
    if refused:
        return None, "social_privacy_refused:" + ",".join(refused)
    return None, "social_too_long"


def _site_diff(root, agency_id, day):
    path = Path(root) / "content" / "agencies.json"
    raw = _read(path, "site_update_invalid")
    if raw is None:
        raise NextStepsError("site_file_missing")
    text = raw.decode("utf-8", "replace")
    doc = _json(raw, "site_update_invalid")
    indent = next((len(line) - len(line.lstrip(" ")) for line in text.splitlines()[1:] if line.startswith(" ")), 2) or 2
    entry = next((e for e in doc if isinstance(e, dict) and e.get("agency_id") == agency_id), None) \
        if isinstance(doc, list) else None
    if entry is None:
        raise NextStepsError("agency_not_in_content")
    status = f"Records received {day}; under review"
    profile = entry.get("profile")
    if profile is None:
        profile = entry["profile"] = {}
    if not isinstance(profile, dict):
        raise NextStepsError("site_update_invalid")
    if profile.get("status") == status:
        return None
    before = json.dumps(doc, indent=indent, ensure_ascii=False) + "\n"
    profile["status"] = status
    try:
        content.load_agencies(doc, "content/agencies.json")
    except content.ContentError:
        raise NextStepsError("site_update_invalid") from None
    after = json.dumps(doc, indent=indent, ensure_ascii=False) + "\n"
    return "".join(difflib.unified_diff(before.splitlines(True), after.splitlines(True), fromfile="content/agencies.json",
                                        tofile="content/agencies.json (proposed)", n=2))


def _text(value):
    """A proposal field used as wording: a short single-line string, else absent (never guessed)."""
    text = " ".join(value.split()) if isinstance(value, str) else ""
    return text if text and len(text) <= MAX_FIELD and '"' not in text else ""


def _window(p, default):
    """Dates only when the proposal carries them as YYYY-MM-DD; else the record-anchored default (misuse leads) or nothing."""
    start, end = (v if isinstance(v, str) and DAY.fullmatch(v) else "" for v in (p.get("date_from"), p.get("date_to")))
    if start and end:
        return f"{start} to {end}"
    return f"{start and 'since ' + start}{end and 'up to ' + end}" or (default or "")


def _ask(p):
    """-> 'Please provide <record>[ held by <custodian>][ for <window>]. This would show whether <tests>[ (<cite>)].'"""
    spec = ASKS.get((p["type"], p.get("detector_or_field"))) or ASKS.get((p["type"], None)) or GAP_ASK
    page, label = p.get("page"), _label(p)
    fill = lambda s: s.format(page=page, label=label)  # noqa: E731 - a page-less proposal is ledger-only; its templates use no page
    rule = p.get("rule_ref") if isinstance(p.get("rule_ref"), dict) else {}
    cite = _text(rule.get("label") or rule.get("citation"))
    policy = p.get("policy_section") if isinstance(p.get("policy_section"), dict) else {}
    if isinstance(policy.get("page"), int) and not isinstance(policy.get("page"), bool):
        cite = (cite + "; " if cite else "") + f"the agency's policy, page {policy['page']}"
    custodian, window = _text(p.get("custodian")), _window(p, spec.get("window") and fill(spec["window"]))
    text = "Please provide " + fill(spec["record"]) + (f" held by {custodian}" if custodian else "") + \
        (f" for {window}" if window else "") + ". This would show whether " + fill(spec["tests"])
    if spec.get("consistent"):
        return text + f" {cite or CLAIM_FALLBACK}."
    return text + (f" ({cite})" if cite else "") + "."


def _probe(name, request, group):
    asks, recorded = [], False
    for number, p in enumerate(group, 1):
        ask = _ask(p)
        quote = " ".join(str(p.get("quote") or "").split()).replace('"', "'")  # inner double quotes would end the quotation
        if p.get("item_id") is None and p.get("page") is None:
            # ledger-only proposal (no received record): cite the request ledger, not a record page
            asks.append(f'{number}. {ask} Our request ledger shows: "{quote}"')
            continue
        recorded = True
        asks.append(f'{number}. {ask} The record states, on page {p.get("page")}: "{quote}"')
    unquoted = "\n".join(re.sub(r'"[^"\n]*"', " ", a) for a in asks)
    if legal_claims.legal_claims(unquoted):
        return None
    scope = "request " + request if request else "our requests to this agency (agency-wide)"
    intro = ("Thank you for the records provided. To understand them fully, we ask for the following:" if recorded else
             "We are following up on our public records request. We ask for the following:")
    return (f"{draft_templates.DRAFT_BANNER}\n\nTo: {name}\nRe: follow-up on {scope}\n\n{intro}\n\n"
            + "\n".join(asks) + "\n\n" + draft_templates.FOOTER)


def recommend(proposals_doc, agencies, *, run_id, root=None, received=None, base_url=None):
    """Pure given its inputs (``root`` is only read for the site diff). -> {"drafts": [...], "diagnostics": [...], "skipped_low": n}."""
    names = {a["agency_id"]: a["name"] for a in agencies}
    drafts, diagnostics, skipped_low = [], [], 0
    days, with_records = {}, set()
    for item in (received or {}).get("items", []):
        if not isinstance(item, dict) or item.get("kind") != "records":
            continue  # denials, extensions, fee letters and unknown kinds are not records arriving
        with_records.add(item.get("agency_id"))
        day = str(item.get("received_at") or "")[:10]
        if DAY.fullmatch(day) and item.get("agency_id"):
            days[item["agency_id"]] = max(days.get(item["agency_id"], ""), day)

    def diag(code, agency=None):
        diagnostics.append({"code": code.split(":")[0], "agency_id": agency, **({"categories": code.split(":")[1].split(",")}
                                                                                 if ":" in code else {})})
    for entry in proposals_doc.get("agencies", []):
        agency, by_request = entry["agency_id"], []
        for req in entry.get("requests", []):
            keep = [p for p in req.get("proposals", []) if p.get("confidence") in ELIGIBLE]
            skipped_low += len([p for p in req.get("proposals", []) if p.get("confidence") not in ELIGIBLE])
            if keep:
                by_request.append((req.get("request_id"), keep))
        if not by_request:
            continue
        group = [p for _, g in by_request for p in g]
        ids = [p["proposal_id"] for p in group]
        name = names.get(agency)
        if name is None:
            diag("agency_not_in_content", agency)
        else:
            text, problem = _social(name, group, base_url, agency in with_records)
            if problem:
                diag(problem, agency)
            else:
                drafts.append({"kind": SOCIAL, "agency_id": agency, "request_id": AGENCY_WIDE, "body": text,
                               "item_id": _item_id(SOCIAL, agency, None, ids),
                               "evidence": _evidence(group, f"{len(group)} proposal(s) of confidence high or medium for "
                                                            "this agency; a short factual post says "
                                                            + ("records arrived and are under review."
                                                               if agency in with_records else
                                                               "we are following up (no records received yet)."))})
            day = days.get(agency)
            if root is None:
                pass
            elif day is None:
                diag("received_date_missing", agency)
            else:
                try:
                    diff = _site_diff(root, agency, day)
                except NextStepsError as error:
                    diag(error.code, agency)
                else:
                    if diff:
                        drafts.append({"kind": SITE, "agency_id": agency, "request_id": AGENCY_WIDE, "body": diff,
                                       "item_id": _item_id(SITE, agency, None, ids, day),
                                       "evidence": _evidence(group, "The agency page should say records were received and "
                                                                    "are under review; the diff changes profile.status only.")})
        for request, keep in by_request:
            body = _probe(name or agency, request, keep)
            if body is None:
                diag("probe_legal_claim_flagged", agency)
                continue
            drafts.append({"kind": PROBE, "agency_id": agency, "request_id": request or AGENCY_WIDE, "body": body,
                           "item_id": _item_id(PROBE, agency, request, [p["proposal_id"] for p in keep]),
                           "evidence": _evidence(keep, "Each ask answers the gap or lead named in its evidence row.")})
    return {"drafts": drafts, "diagnostics": diagnostics, "skipped_low": skipped_low}


def _load(project, run_id, campaign_root):
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id) or run_id in (".", ".."):
        raise NextStepsError("run_id_invalid")
    outcomes = Path(os.path.abspath(project)) / "run-outputs" / run_id / "outcomes"
    raw = _read(outcomes / "gap-proposals.json", "proposals_invalid")
    if raw is None:
        return None, None, None
    doc = _json(raw, "proposals_invalid")
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA or not isinstance(doc.get("agencies"), list):
        raise NextStepsError("proposals_invalid")
    if doc.get("run_id") != run_id:
        raise NextStepsError("proposals_stale")
    rec_raw = _read(outcomes / "received-items.json", "proposals_invalid")
    received = _json(rec_raw, "proposals_invalid") if rec_raw is not None else {}
    try:
        agencies = content.load_campaign_agencies(campaign_root)
    except (content.ContentError, OSError, ValueError):
        raise NextStepsError("content_invalid") from None
    return doc, agencies, received


def queue_run_next_steps(project, run_id, *, campaign_root, base_url=None, dry_run=False):
    try:
        doc, agencies, received = _load(project, run_id, campaign_root)
    except NextStepsError as error:
        return {"queued": 0, "skipped": error.code}
    if doc is None:
        return {"queued": 0, "skipped": "proposals_missing"}
    try:
        result = recommend(doc, agencies, run_id=run_id, root=campaign_root, received=received, base_url=base_url)
    except (KeyError, TypeError, AttributeError):
        return {"queued": 0, "skipped": "proposals_invalid"}
    report = {"queued": 0, "existing": 0, "skipped_low": result["skipped_low"], "diagnostics": result["diagnostics"]}
    if dry_run:
        report["drafts"] = result["drafts"]
        return report
    known = {r["id"] for r in approval_queue.load_queue(project)}
    for draft in result["drafts"]:
        ident = approval_queue.draft_id(draft["item_id"], draft["kind"])
        approval_queue.add_draft(project, source_run_id=run_id, **draft)
        report["existing" if ident in known else "queued"] += 1
        known.add(ident)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(prog="records next-steps", description="Queue recommended next-step drafts. Sends and publishes nothing.")
    parser.add_argument("--project", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--campaign-root", required=True)
    parser.add_argument("--base-url")
    parser.add_argument("--dry-run", action="store_true", help="print the recommendations as JSON and write nothing")
    args = parser.parse_args(argv)
    try:
        report = queue_run_next_steps(args.project, args.run_id, campaign_root=args.campaign_root,
                                      base_url=args.base_url, dry_run=args.dry_run)
    except approval_queue.ApprovalQueueError as error:
        print(error.code, file=sys.stderr)
        return 3
    print(_canon(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
