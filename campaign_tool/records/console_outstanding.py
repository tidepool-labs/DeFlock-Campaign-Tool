"""Read-only Home summary of asked items not produced; machine reading, not a finding."""
import urllib.parse

from . import console_board as cb, console_layout, item_tiers
from .outcomes.reading import esc

LABEL = "From a machine reading of their replies. Check before relying on it; it does not prove the records exist."
# Plain words for item_tiers.STATES (AGE-3184); "produced" items are not listed here.
STATE_WORDS = {"withheld": "Held back", "exemption cited": "Held back, citing an exemption",
               "no records stated": "They say they have none", "not addressed": "Not answered",
               "unclear": "Answer unclear", item_tiers.NOT_RATED: "Not checked yet"}


def outstanding(model):
    """Non-produced asks, ordered by tier, agency, request and source document order."""
    if model["tiers"]["state"] != "ok":
        return []
    requests = {}
    for req in cb._requests(model):
        for ident in (req.get("request_id"), req.get("ledger_request_id")):
            if ident is not None:
                requests[(req.get("agency_key"), ident)] = req
    rows = []
    for req in model["tiers"]["doc"]["requests"]:
        agency, ident = req.get("agency_key"), req.get("request_id")
        timeline = requests.get((agency, ident), {})
        asks = req["asks"]
        partly = any(a["state"] in item_tiers.DONE for a in asks) and any(
            a["state"] not in item_tiers.DONE for a in asks)
        for ask in asks:
            if ask["state"] in item_tiers.DONE:
                continue
            rows.append({"agency_key": agency, "agency": timeline.get("agency") or agency,
                         "request_id": ident, "ask_id": ask["ask_id"], "tier": ask["tier"],
                         "tier_name": ask["tier_name"], "state": ask["state"], "text": ask["text"],
                         "request_partly_answered": partly, "closed": bool(timeline.get("closed")),
                         "link": "/agency?agency=%s#%s" % (
                             urllib.parse.quote(agency or "", safe=""), urllib.parse.quote(ident or "", safe=""))})
    # Stable sort preserves document order within each request and tier.
    return sorted(rows, key=lambda r: (r["tier"] if r["tier"] is not None else 4,
                                       r["agency"] or "", r["agency_key"] or "", r["request_id"] or ""))


def _display(name):
    name = (name or "").strip()
    if name.casefold().startswith("tracker:"):
        name = name.split(":", 1)[1].strip()
    return name or "Unnamed agency"


def render_outstanding(model):
    """Home 'Records still owed' (AGE-3184, G 12-12 plain words): the count first, then one folded block per agency
    with each item and what happened to it. Agencies with a missing logs-and-audits item come first."""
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
        items = []
        for row in group:
            words = STATE_WORDS.get(row["state"], "Not checked yet")
            if row["closed"]:
                words += " (they closed the request)"
            items.append("<li>%s: %s</li>" % (esc(row["text"][:160]), esc(words)))
        out.append('<details><summary>%s · %d item%s</summary><ul>%s</ul><p><a href="%s">Open %s</a></p></details>' % (
            esc(name), len(group), "" if len(group) == 1 else "s", "".join(items), esc(group[0]["link"]), esc(name)))
    out.append('<p class="muted">%s</p>' % LABEL)
    return "\n".join(out + ["</section>"])
