"""Read-only Home summary of asked items not produced; machine reading, not a finding."""
import urllib.parse
from collections import Counter

from . import console_board as cb, console_layout, item_tiers
from .outcomes.reading import esc

LABEL = "From a machine reading of their replies. Check before relying on it; it does not prove the records exist."
# Plain words for item_tiers.STATES (AGE-3184); "produced" items are not listed here. "not addressed" is the machine
# rating "missing": the ask was not found in the reply text read, which is not proof they did not answer it.
STATE_WORDS = {"withheld": "Held back", "exemption cited": "Held back, citing an exemption",
               "no records stated": "They say they have none", "not addressed": "Not found in their reply",
               "unclear": "Answer unclear", item_tiers.NOT_RATED: "Not checked yet"}


def _sent_day(request):
    """The day the request itself was first sent, from its timeline 'sent' events; None when none is dated."""
    days = [cb._day(e.get("date")) for e in cb._live(request) if e.get("type") == "sent"] if request else []
    days = [d for d in days if d]
    return min(days) if days else None


def outstanding(model):
    """Non-produced asks, ordered by tier, agency, request and source document order."""
    if model["tiers"]["state"] != "ok":
        return []
    requests, places = {}, Counter()
    names = cb.office_names(cb._requests(model))  # one name per office, as its agency page heading
    for req in cb._requests(model):
        # The agency page numbers an agency's requests in this order and gives each block the id request-<number>.
        places[req.get("agency_key")] += 1
        for ident in (req.get("request_id"), req.get("ledger_request_id")):
            if ident is not None:
                requests[(req.get("agency_key"), ident)] = (req, places[req.get("agency_key")])
    rows = []
    for req in model["tiers"]["doc"]["requests"]:
        agency, ident = req.get("agency_key"), req.get("request_id")
        timeline, number = requests.get((agency, ident), ({}, None))
        link = "/agency?agency=%s" % urllib.parse.quote(agency or "", safe="")
        if number:  # opens this request on the agency page, whichever reference (tracker or ledger) Home holds
            link += "&request=%s#request-%d" % (urllib.parse.quote(
                timeline.get("request_id") or timeline.get("ledger_request_id"), safe=""), number)
        asks = req["asks"]
        partly = any(a["state"] in item_tiers.DONE for a in asks) and any(
            a["state"] not in item_tiers.DONE for a in asks)
        for ask in asks:
            if ask["state"] in item_tiers.DONE:
                continue
            rows.append({"agency_key": agency, "agency": names.get(agency) or timeline.get("agency") or agency,
                         "request_id": ident, "ask_id": ask["ask_id"], "tier": ask["tier"],
                         "tier_name": ask["tier_name"], "state": ask["state"], "text": ask["text"],
                         "request_partly_answered": partly, "closed": bool(timeline.get("closed")),
                         "sent": _sent_day(timeline), "number": number, "link": link})
    # Stable sort preserves document order within each request and tier.
    return sorted(rows, key=lambda r: (r["tier"] if r["tier"] is not None else 4,
                                       r["agency"] or "", r["agency_key"] or "", r["request_id"] or ""))


def _display(name):
    name = (name or "").strip()
    if name.casefold().startswith("tracker:"):
        name = name.split(":", 1)[1].strip()
    return name or "Unnamed agency"


def _items(rows):
    items = []
    for row in rows:
        words = STATE_WORDS.get(row["state"], "Not checked yet")
        if row["closed"]:
            words += " (they closed the request)"
        items.append("<li>%s: %s</li>" % (esc(row["text"][:160]), esc(words)))
    return "<ul>%s</ul>" % "".join(items)


def _request_words(row):
    """A request named as the agency page numbers it and by the day it was sent, never by its reference code."""
    sent = (", sent " + console_layout.day(row["sent"])) if row["sent"] else ", sent date not known"
    return ("Request %d" % row["number"] if row["number"] else "A request not in our tracker") + sent


def render_outstanding(model):
    """Home 'Records still owed' (AGE-3184, G 12-12 plain words): the count first, then one folded block per agency
    with each item and what happened to it. Agencies with a missing logs-and-audits item come first. When one agency
    owes items on more than one request, each request gets its own short list and its own link (#2312 review)."""
    out = ['<section id="outstanding"><h2>Records still owed</h2>']
    if model["tiers"]["state"] != "ok":
        return "\n".join(out + ['<p role="status">%s</p></section>' % esc(console_layout.unavailable_note("Records still owed", model["tiers"].get("code")))])
    rows = outstanding(model)
    if not rows:
        return "\n".join(out + ["<p>Nothing is still owed on our records.</p>", '<p class="muted">%s</p>' % LABEL,
                                "</section>"])
    groups = {}
    for row in rows:  # tier order first, so the agency owing a logs or audits item leads
        groups.setdefault(row["agency_key"], []).append(row)
    out.append("<p>%d item%s still owed by %d agenc%s.</p>" % (
        len(rows), "" if len(rows) == 1 else "s", len(groups), "y" if len(groups) == 1 else "ies"))
    for group in groups.values():
        name = _display(group[0]["agency"])
        requests = {}
        for row in group:
            requests.setdefault(row["request_id"], []).append(row)
        if len(requests) == 1:
            body = '%s<p><a href="%s">Open %s</a></p>' % (_items(group), esc(group[0]["link"]), esc(name))
        else:  # in the agency page's own order, so "Request 2" here is Request 2 there; one not in the tracker last
            ordered = sorted(requests.values(), key=lambda rs: (rs[0]["number"] is None, rs[0]["number"] or 0))
            body = "".join('<p class="request">%s</p>%s<p><a href="%s">%s</a></p>' % (
                esc(_request_words(rs[0])), _items(rs), esc(rs[0]["link"]),
                esc("Open request %d" % rs[0]["number"] if rs[0]["number"] else "Open %s" % name))
                for rs in ordered)
        out.append('<details><summary>%s · %d item%s</summary>%s</details>' % (
            esc(name), len(group), "" if len(group) == 1 else "s", body))
    out.append('<p class="muted">%s</p>' % LABEL)
    return "\n".join(out + ["</section>"])
