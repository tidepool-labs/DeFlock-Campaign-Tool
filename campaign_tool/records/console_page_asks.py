"""Private, read-only agency correspondence and the cited questions we have already asked."""
from urllib.parse import parse_qs, quote

from . import ask_gate, ask_ledger as ledger, console_layout, meeting_claims
from .outcomes.reading import esc

PATHS = ("/asks",)
NAV = ("Past requests", 31)
STATUS = {"produced": "Records provided", "answered": "Answered", "denied": "Denied",
          "no-records": "No records found", "closed": "Closed", "pending": "Waiting for a reply"}
CHECK = {"SEND": "Ready for your review", "FIX": "Changes needed", "HOLD": "Draft on hold"}
SECONDARY = {"quoted": "Quoted by the agency", "restated": "Restated by the agency"}
STYLE = """
.ask-list{list-style:none;padding:0}.ask-list li{border-top:1px solid var(--line)}
.ask-list a{display:flex;flex-wrap:wrap;justify-content:space-between;gap:.25rem 1rem;padding:.85rem 0;
 min-height:44px;overflow-wrap:anywhere}.ask-list small{color:var(--muted)}
.asks{min-width:0;background:var(--card);border:1px solid var(--line);border-radius:.75rem;padding:1rem}
.asks h2,.asks h3{margin:.25rem 0 .6rem}.asks h3{font-size:1rem;margin-top:1rem}
.asks details{border-top:1px solid var(--line)}.asks summary{cursor:pointer;min-height:44px;padding:.65rem 0}
.asks small{color:var(--muted)}.asks p,.ask-text{white-space:pre-wrap}
.asks,.ask-text{overflow-wrap:anywhere}.ask-gate{margin:1rem 0}.asks .diag{margin:.5rem 0}
.asks a,.ask-jump{display:inline-block;min-height:44px;padding:.6rem 0}
.ask-pair{display:grid;gap:1rem;align-items:start}.ask-pair>*{min-width:0}
.ask-text{margin:0;line-height:1.6}.ask-pair .asks{font-size:1rem}
@media(min-width:58rem){
 .ask-jump{display:none}
 main:has(.ask-pair){max-width:78rem}.ask-pair{grid-template-columns:1.1fr 1fr}
 .ask-pair .asks{position:sticky;top:1rem;max-height:80vh;overflow:auto}}
"""


def _checked(stamp):
    try:
        return ledger.mailbox_time(stamp).strftime("Mail checked %b %d, %Y at %I:%M %p %Z")
    except (ValueError, TypeError, OverflowError):
        return "Last mail check unknown"


def _claim(ref, claim):
    if "finding" not in claim:  # A recorded search of the meetings that found no claim.
        return "<p>%s</p>" % esc(" · ".join((ref, "No meeting claim found", "Searched through " + claim["date"])))
    return "<p>%s</p>" % esc(" · ".join((ref, claim["date"], claim["source"], claim["locator"],
                                         claim["finding"].capitalize())))


def panel(data, key):
    agency = data["agencies"][key]
    asks, messages = agency["asks"], agency["messages"]
    out = ['<section class="asks" id="office-history" aria-label="Prior correspondence" tabindex="0">',
           '<a href="/asks">All agencies</a><h2>%s</h2>' % esc(agency["name"]),
           '<small>%s</small>' % esc(_checked(data["synced"]))]
    for gap in ledger.gaps(data, key):
        out.append('<p class="diag">%s</p>' % esc(gap))
    vendors = data.get("strategy", {}).get("vendors", {}).get(key)
    if vendors:
        out.append("<p>Plate-reader vendor in our records · %s</p>" % esc(
            "Not shown" if vendors[0]["vendor"] == "unknown" else " · ".join(v["name"] for v in vendors)))
    if asks and messages:
        out.append('<br><a href="#past-messages">Jump to messages</a>')
    out.append("<h3>Questions we asked · %d</h3>" % len(asks))
    if not asks:
        out.append("<p>No numbered questions in the available history.</p>")
    sources = {m["cite"]: SECONDARY[m["type"]] for m in messages if m["type"] in SECONDARY}
    for ask in reversed(asks):
        refs = " · ".join([ask["id"], *ask["refs"]])
        if ask["cite"] in sources:
            refs += " · " + sources[ask["cite"]]
        out.append('<details><summary><strong>Item %s</strong> · %s<br><small>%s</small></summary>'
                   '<small>Request %s · %s</small><p>%s</p></details>' % tuple(map(esc, (
                       ask["number"], STATUS.get(ask["status"], "Outcome unknown"), ask["date"],
                       ask["request"], refs, ask["text"]))))
    out.append('<h3 id="past-messages">Messages · %d</h3>' % len(messages))
    if not messages:
        out.append("<p>No messages in the available history.</p>")
    for msg in reversed(messages):
        label = sources.get(msg["cite"], "Sent" if msg["type"] == "sent context" else msg["type"].capitalize())
        out.append('<details><summary>%s · %s</summary><small>Request %s · %s</small><p>%s</p></details>' %
                   tuple(map(esc, (msg["date"], label, msg["request"], msg["cite"], msg["text"]))))
    for group, label in (("questions", "Open questions"), ("holds", "Questions on hold")):
        questions = data.get("strategy", {}).get(group, {}).get(key, {})
        if not questions:
            continue
        out.append("<h3>%s · internal only</h3>" % label)
        for name, question in questions.items():
            out.append("<p>%s</p>" % esc(question))
            for ref, claim in meeting_claims.registry(data["strategy"], key).items():
                if name in claim["questions"]:
                    out.append(_claim(ref, claim))
    return "".join(out) + "</section>"


def assessment(data, row):
    result = ask_gate.result(data, row)
    out = ['<section class="asks ask-gate"><h2>%s</h2>' % CHECK.get(result["verdict"], "Draft on hold")]
    if result["verdict"] == "SEND":
        out.append("<p>Read the letter before you decide. Approving it does not send it.</p>")
    elif result["verdict"] == "FIX":
        out.append("<p>Check the items below. Save any changes for a new review.</p>")
    for gap in result["gaps"]:
        out.append('<p class="diag">%s</p>' % esc(gap))
    contact = result.get("first_contact")
    if contact:
        out.append("<h3>First contact</h3><p>No earlier messages appear for this office.</p>")
        for problem in contact["problems"]:
            out.append('<p class="diag">%s</p>' % esc(problem))
    for problem in result.get("vendor", []):
        out.append('<p class="diag">%s</p>' % esc(problem))
    for item in result["items"]:
        refs = item["prior"] + item["answers"] + item["held"]
        title = "Whole letter" if item["number"] == "letter" else "Item " + item["number"]
        kind = {"NEW": "New question", "FOLLOW-UP": "Follow-up"}.get(item.get("verdict"), "Needs review")
        if item.get("problems"):
            kind = "Check this item"
        if refs:
            kind += " · 1 possible match" if len(refs) == 1 else " · %d possible matches" % len(refs)
        out.append('<details><summary>%s · %s</summary>' % (esc(title), kind))
        if "specificity" in item:
            out.append('<p>%s of 4 required details · %s</p>' % (esc(item["specificity"]), esc(item.get("verdict", ""))))
        for label, field in (("Open question", "purpose"), ("Office", "custodian"), ("Record", "record"),
                             ("From", "from"), ("Through", "through"), ("Earlier", "earlier"),
                             ("Remaining gap", "reason"), ("Excluded", "exclude")):
            if item.get(field):
                out.append("<p><strong>%s</strong> %s</p>" % (label, esc(item[field])))
        if item.get("claims"):
            out.append("<strong>Meeting claims this item tests</strong>")
            claims = meeting_claims.registry(data["strategy"], result["agency"])
            out.extend(_claim(ref, claims[ref]) for ref in item["claims"] if ref in claims)
        for problem in item.get("problems", []):
            out.append('<p class="diag">%s</p>' % esc(problem))
        if item.get("paused"):
            out.append('<p class="diag">On hold · %s</p>' % esc(" · ".join(item["paused"])))
        if refs:
            out.append("<p>Compare with %s</p>" % esc(" · ".join(refs)))
        out.append("</details>")
    # SEND is the reviewer's assessment of the text. Never present it as an instruction to send.
    out.append('<details class="ask-report"><summary>Review details</summary><p>Draft check · %s</p>' %
               esc(result["verdict"]))
    if result.get("reviewer"):
        out.append("<p>Independent review %s · %s</p>" % (esc(result["reviewer"]), esc(result["recommendation"])))
    if contact:
        for number, names in contact["exceptions"].items():
            out.append("<p>Item %s follows a different plan. Check the private reason under %s.</p>" %
                       (esc(number), esc(", ".join(names))))
    return "".join(out) + "</details></section>"


def beside(row, data):
    if data:
        try:
            key = ledger.custodian(data, row)
        except ledger.ERRORS:
            return '<p class="diag">Verify the office responsible for this request.</p>'
        if key in data["agencies"]:
            return ('<div class="ask-pair"><section><h2>Draft letter</h2>'
                    '<a class="ask-jump" href="#office-history">Read past requests and replies</a>'
                    '<p class="ask-text">%s</p></section>%s</div>' % (esc(row["body"]), panel(data, key)))
    return '<p class="diag">Agency history is missing. <a href="/asks">Check past requests</a>.</p>'


def serve(handler):
    args = parse_qs(handler.path.partition("?")[2], keep_blank_values=True)
    if args and (set(args) != {"agency"} or len(args["agency"]) != 1):
        handler._fail(400)
        return True
    data = handler.options["source"].ask_history()
    out = ["<h1>Review past requests</h1>"]
    if not data:
        out.append('<p class="diag">History is unavailable. Check for missing messages or files before drafting.</p>')
    elif args:
        key = args["agency"][0]
        if key not in data["agencies"]:
            handler._fail(404)
            return True
        out.append(panel(data, key))
    else:
        out.append('<p>Choose an agency to see what we asked and how it replied.</p><ul class="ask-list">')
        for key, agency in sorted(data["agencies"].items(), key=lambda item: item[1]["name"]):
            n, m = len(agency["asks"]), len(agency["messages"])
            out.append('<li><a href="/asks?agency=%s"><strong>%s</strong><small>%d question%s · %d message%s%s</small></a></li>' %
                       (quote(key, safe=""), esc(agency["name"]), n, "" if n == 1 else "s", m, "" if m == 1 else "s",
                        " · Incomplete" if ledger.gaps(data, key) else ""))
        out.append("</ul>")
    handler._send(200, console_layout.shell(NAV[0], "".join(out), NAV[0], page_style=STYLE))
    return True
