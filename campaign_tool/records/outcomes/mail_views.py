"""Project the same run's private filings onto requests, events and the unresolved inbox."""
from datetime import datetime, timezone
from pathlib import Path

from . import timeline as tl
from . import mail_routing

WORDS = {
    "sent": "We sent the request",
    "followup": "We sent a follow-up",
    "auto_reply": "Automatic reply",
    "status": "They are checking the status",
    "submission": "Portal submission recorded",
    "acknowledgement": "They acknowledged receipt",
    "deflection": "They referred us to a website",
    "records": "Records arrived",
    "duplicate_closed": "The duplicate was closed",
    "history": "Agency correspondence in the office history",
}
STEPS = {
    "auto_reply": "Wait for a substantive response. An automatic reply only confirms delivery.",
    "status": "Track the agency’s status check and ask for a production date if needed.",
    "submission": "Watch for the agency’s determination on this request.",
    "acknowledgement": "Watch for the agency’s determination on this request.",
    "deflection": "Compare the link with each requested item and review a follow-up for any gaps.",
    "records": "Check the delivered records against the request and list anything still missing.",
    "sent": "Watch for a reply to the sent letter.",
    "followup": "Check for a response to the follow-up.",
    "reply": "Check what the agency answered and record any remaining gaps.",
}


def identity(item):
    source = item.get("filing") or item
    return source.get("agency_id"), source.get("request_id")


def for_run(project, run_id):
    from . import received_items as ri
    run = Path(project) / "run-outputs" / run_id
    try:
        folder = ri._safe_dir(run / "outcomes")
        doc = tl._loads(tl._read_bytes(folder / "received-items.json"))
    except FileNotFoundError:
        return None
    if not isinstance(doc, dict) or "mail_filing" not in doc:
        return None
    tl._need(doc.get("schema") == ri.SCHEMA and doc.get("run_id") == run_id, "mail_run_identity")
    return doc


def add_requests(records, received):
    """Merge on the agency and external reference. A reminder cannot restart a statutory clock."""
    filing = (received or {}).get("mail_filing")
    if not filing or filing.get("error"):
        return
    by_internal = {(key[0], r["ledger_id"]): key for key, r in records.items() if r["ledger_id"]}
    for mail in filing["requests"]:
        key = mail["agency_id"], mail["request_id"]
        key = by_internal.get(key, key)
        row = records.setdefault(key, {"agency": mail["agency"], "request_id": key[1], "ledger_id": None,
                                      "issues": [], "sources": [], "status": "open"})
        if not row.get("submitted_at") and not row.get("received_at"):
            row["submitted_at"] = mail["submitted_at"]
        if mail["received_at"] and not row.get("received_at") and row.get("submitted_at") == mail["submitted_at"]:
            row["received_at"] = mail["received_at"]
        for source in mail["sources"]:
            row["sources"].append({"file": "received-items.json", "row": source["item_id"], **source})
    for item in received.get("items", []):
        if item.get("filing") and item["filing"]["kind"] != "sent":
            case = identity(item)
            key = by_internal.get(case, case)
            if key in records:
                records[key].setdefault("inbox", {})[item["original_sha256"]] = item["filing"]["at"]


def held_deliveries(received, occurrences):
    """Do not let an older typed join or inherited attachment count an explicitly held letter as an answer."""
    held = {i["original_sha256"] for i in (received or {}).get("items", []) if i.get("message_link_held")}
    if not held:
        return set()
    children, pending, blocked = {}, [], set()
    for oid, row in occurrences.items():
        if row["original_sha256"] in held:
            pending.append(oid)
        children.setdefault(row.get("parent_occurrence_id"), []).append(oid)
    while pending:
        oid = pending.pop()
        if oid not in blocked:
            blocked.add(oid)
            pending.extend(children.get(oid, ()))
    return blocked


def event(item, row):
    info = item["filing"]
    label = info["kind"]
    when = info["at"] or item["received_at"]
    day = tl._correspondence_date(when)
    kind = tl.ITEM_EVENT.get(item["kind"], "received")
    if label == "sent":
        if row.get("submitted_at") and day and day > row["submitted_at"]:
            kind, label = "our follow-up sent", "followup"
        else:
            kind = "sent"
    elif label in ("acknowledgement", "submission"):
        kind = "acknowledged"
    elif label == "records":
        kind = "production"
    elif label in ("auto_reply", "status", "deflection", "duplicate_closed"):
        kind = "received"
    source = {"kind": "sent_mail" if info["kind"] == "sent" else "received_item", "item_id": item["item_id"],
              "basis": info["basis"]}
    if info["kind"] == "sent":
        source.update(draft_id=info["draft_id"], revision=info["revision"])
    reference = row.get("request_id") or ""
    return tl._event(tl._day(day), kind, WORDS.get(label, kind), source, correspondence_date=day,
                     analysed=item.get("comparison_status") not in (None, "unresolved"),
                     reference=reference if mail_routing.NUMBER.fullmatch(reference) else None,
                     mail_kind=label, mail_at=when, duplicate=info.get("duplicate"))


def action(row, live, default):
    """A new inbound is actionable even when its first receipt and a later sync share the same day."""
    if default["owner"] in ("G", "none"):
        return default
    times = []
    for e in live:
        if not e.get("mail_kind") or e.get("duplicate") or e.get("superseded"):
            continue
        try:
            stamp = datetime.fromisoformat(e["mail_at"].replace("Z", "+00:00"))
            if stamp.tzinfo is not None:
                times.append((stamp.astimezone(timezone.utc), e["mail_kind"]))
        except (TypeError, ValueError, AttributeError):
            pass
    if not times:
        return default
    latest_sent = max((stamp for stamp, kind in times if kind in ("sent", "followup")), default=None)
    substantive = [(stamp, kind) for stamp, kind in times
                   if (not latest_sent or stamp >= latest_sent)
                   and kind in ("records", "status", "deflection", "reply", "extension", "denial", "fee")]
    stamp, key = max(substantive or times)
    # Later substantive events supersede this cue. A subsequent auto-reply cannot erase a production.
    if any(e.get("date") and e["date"] > tl._correspondence_date(stamp.isoformat())
           and e["type"] in ("determination", "production", "denial", "closed") for e in live):
        return default
    if key in ("submission", "acknowledgement", "auto_reply", "sent") and (
            (row.get("deadline") or {}).get("state") == "past_due_reminder"):
        return default
    return {"owner": "coordinator", "action": STEPS[key]} if key in STEPS else default


def summary(e):
    """Only known administrative words and previously checked reference numbers, never raw header text."""
    kind = e.get("mail_kind")
    if not isinstance(kind, str) or kind not in WORDS:
        return None
    what = WORDS[kind]
    ref, duplicate = e.get("reference"), e.get("duplicate")
    if isinstance(ref, str) and mail_routing.NUMBER.fullmatch(ref):
        if isinstance(duplicate, str) and mail_routing.REF.fullmatch(duplicate):
            return ("The portal closed duplicate %s of request %s." if kind == "duplicate_closed"
                    else "Separate portal entry %s duplicates request %s.") % (duplicate, ref)
        what += " for " + ref
    return what


def on_timeline(filing, requests, history):
    """Count dated receipt events and office history, never a proposal, promised date or unrelated office."""
    expected = {m["item_id"]: m for m in filing["inbound"]}
    reviewed = set()
    for entry in filing["history"]:
        route = expected.get(entry["item_id"])
        if (route and entry["agency_id"] and not entry.get("conflict")
                and route.get("agency_id") in (None, entry["agency_id"])
                and entry["date"] == tl._correspondence_date(route["received_at"])):
            reviewed.add((entry["item_id"], entry["agency_id"], entry["date"]))
    seen = {h["item_id"] for h in history if tl._day(h["date"]) and not h.get("conflict")
            and (h["item_id"], h["agency_id"], h["date"]) in reviewed}
    for row in requests:
        for event in row["events"]:
            source = event.get("source") or {}
            if (source.get("kind") != "received_item" or event.get("superseded") or not tl._day(event["date"])
                    or event["type"] not in tl.ITEM_EVENT.values()):
                continue
            ident = source["item_id"]
            route = expected.get(ident)
            if (route and route.get("agency_id") and route.get("request_id")
                    and tl._matches(row, route["agency_id"], route["request_id"])
                    and event["date"] == tl._correspondence_date(route["received_at"])):
                seen.add(ident)
    return seen


def inbox(filing, requests, drafts):
    """Unresolved and unadopted mail still count. Link only to a single pending decision for the same original."""
    from ..draft_templates import MESSAGE_LINK
    from . import received_items
    if filing.get("error"):
        return {"error": "filing_unavailable"}
    history = filing["history"]
    seen = on_timeline(filing, requests, history)
    choices = {}
    for draft in drafts:
        if draft.get("kind") == MESSAGE_LINK and draft.get("status") == "pending" and draft.get("item_id"):
            choices.setdefault(received_items.item_id(draft["item_id"]), []).append(draft["id"])
    missing = []
    for row in filing["inbound"]:
        if row["item_id"] in seen:
            continue
        matches = choices.get(row["item_id"], [])
        missing.append(dict(row, decision=matches[0] if len(matches) == 1 else None))
    return {"total": len(filing["inbound"]), "history": history, "unmatched": missing,
            "unregistered_sent": filing["unregistered_sent"], "inactive_crosswalks": filing["inactive_crosswalks"]}


def _arrival(row):
    """Compare instants even across a clock change. Keep unknown times visible first. Returns the instant and the
    Pacific time in words to the minute and to the second ("Dec 18, 2026 at 2:06 PM", "... at 2:06:10 PM")."""
    from ..ask_ledger import mailbox_time
    try:
        local = mailbox_time(row["received_at"])
        day = "%s %d, %d at %d:%02d" % (local.strftime("%b"), local.day, local.year, local.hour % 12 or 12, local.minute)
        noon = local.strftime("%p")
        return local.astimezone(timezone.utc), "%s %s" % (day, noon), "%s:%02d %s" % (day, local.second, noon)
    except (ValueError, TypeError, OverflowError):
        return datetime.min.replace(tzinfo=timezone.utc), "Time not known", "Time not known"


def _plural(count, one, many):
    return "%d %s" % (count, one if count == 1 else many)


def unmatched_panel(timeline):
    """Emails G still has to match to a request, in plain words (AGE-3184): no headers, message text, private links
    from an agency, or message ids. Each email is named by when it arrived, so G can find it in the inbox; the
    second is shown only when two emails arrived in the same minute, and emails that still read the same share one
    row with no choice link, since nothing on the page could tell G which inbox email is which."""
    from ..draft_templates import MESSAGE_LINK
    from .reading import esc
    mail = timeline.get("agency_mail", {})
    if mail.get("error"):
        return ('<section role="alert"><h2>Agency emails cannot be shown</h2><p>The list of emails from agencies '
                'could not be read just now. Look in your inbox for new ones.</p></section>')
    rows = mail.get("unmatched") or []
    out = []
    sent, portal = mail.get("unregistered_sent", 0), mail.get("inactive_crosswalks", 0)
    if sent or portal:
        lines = []
        if sent:
            lines.append("%s you sent %s not linked to a request we know." % (
                _plural(sent, "letter", "letters"), "is" if sent == 1 else "are"))
        if portal:
            lines.append("%s %s not linked to the email %s came from." % (
                _plural(portal, "portal entry", "portal entries"), "is" if portal == 1 else "are",
                "it" if portal == 1 else "they"))
        out.append('<section role="alert"><h2>Check your sent mail</h2><p>%s</p></section>' % " ".join(lines))
    if not rows:
        return "".join(out)
    out += ['<section class="task" id="unmatched"><h2>%s to match to a request</h2>'
            % _plural(len(rows), "email from an agency", "emails from agencies"),
            '<p>Choose the request each email answers. Your letter in Sent can help. If no request fits, leave the '
            'email; the team will look at it.</p><ol>']
    steps = {"unregistered_reference": "It gives a request number we do not know.",
             "shared_portal": "Check which office and portal number it is about.",
             "held": "It was set aside. Check why.",
             "conflicting_evidence": "Its details do not agree with each other. Compare it with your letter."}
    arrivals = sorted(((*_arrival(row), row) for row in rows), key=lambda item: (item[0], item[3]["item_id"]))
    minutes = [minute for _, minute, _, _ in arrivals]
    shown = [second if minutes.count(minute) > 1 else minute for _, minute, second, _ in arrivals]
    # Emails that still read the same (the same second, or no known time) cannot be told apart in the inbox without a
    # message id (RETURN e5ae7553), so they share one row with no choice link: a wrong choice cannot be made here.
    done = set()
    for when, (_, _, _, row) in zip(shown, arrivals):
        if shown.count(when) > 1:
            if when not in done:
                done.add(when)
                out.append('<li><strong>%s</strong><br>%d emails show this time, so this page cannot tell them apart. '
                           'Find them in your inbox. The team will match them.</li>' % (esc(when), shown.count(when)))
            continue
        step = steps.get(row["basis"], "Read the email.")
        decision = row.get("decision")
        link = ('<a href="/review?id=%s" aria-label="Choose the request for the email of %s">Choose the request</a>'
                % (esc(decision), esc(when))) if decision else "Find it in your inbox."
        out.append('<li><strong>%s</strong><br>%s %s</li>' % (esc(when), step, link))
    out.append('</ol><a href="/drafts?kind=%s&amp;state=pending">All emails waiting for a request</a></section>'
               % MESSAGE_LINK)
    return "".join(out)
