"""Private, read-only agency correspondence and the cited questions we have already asked."""
from urllib.parse import parse_qs, quote

from . import ask_gate, ask_ledger as ledger, console_layout
from .outcomes.reading import esc

PATHS = ("/asks",)
NAV = ("Ask ledger", 31)
STYLE = """
.asks{min-width:0;background:var(--card);border:1px solid var(--line);border-radius:.75rem;padding:1rem}
.asks h2,.asks h3{margin:.25rem 0 .6rem}.asks h3{font-size:1rem;margin-top:1rem}
.asks details{border-top:1px solid var(--line);padding:.45rem 0}.asks summary{cursor:pointer}
.asks small{color:var(--muted)}.asks p,.ask-text{white-space:pre-wrap}
.asks,.ask-text{overflow-wrap:anywhere}.ask-gate{margin:1rem 0}.asks summary{padding:.35rem}
.ask-pair{display:grid;gap:1rem;align-items:start}.ask-pair>*{min-width:0}
.ask-text{margin:0;line-height:1.6}.ask-pair .asks{font-size:1rem}
@media(min-width:58rem){
 main:has(.ask-pair){max-width:78rem}.ask-pair{grid-template-columns:1.1fr 1fr}
 .ask-pair .asks{position:sticky;top:1rem;max-height:80vh;overflow:auto}}
"""


def panel(data, key):
    agency = data["agencies"][key]
    asks, messages = agency["asks"], agency["messages"]
    out = ['<section class="asks" aria-label="Prior correspondence" tabindex="0">',
           '<a href="/asks">All agencies</a><h2>%s</h2>' % esc(agency["name"]),
           '<small>Mailbox checked %s</small>' % esc(data["synced"])]
    for gap in ledger.gaps(data, key):
        out.append('<p class="diag">%s</p>' % esc(gap))
    out.append("<h3>Ask ledger · %d</h3>" % len(asks))
    if not asks:
        out.append("<p>No numbered asks in the available history.</p>")
    for ask in reversed(asks):
        refs = " · ".join([ask["id"], *ask["refs"]])
        out.append('<details><summary><strong>%s · Item %s</strong> · %s<br><small>%s · %s</small></summary>'
                   '<p>%s</p></details>' % tuple(map(esc, (ask["request"], ask["number"], ask["status"],
                                                           ask["date"], refs, ask["text"]))))
    out.append("<h3>Correspondence · %d</h3>" % len(messages))
    if not messages:
        out.append("<p>No messages in the available history.</p>")
    for msg in reversed(messages):
        out.append('<details><summary>%s · %s · %s<br><small>%s</small></summary><p>%s</p></details>' %
                   tuple(map(esc, (msg["date"], msg["type"].capitalize(), msg["request"], msg["cite"], msg["text"]))))
    for group, label in (("questions", "Open questions"), ("holds", "Questions on hold")):
        questions = data.get("strategy", {}).get(group, {}).get(key, {})
        if not questions:
            continue
        out.append("<h3>%s · internal only</h3>" % label)
        for name, question in questions.items():
            out.append("<p><strong>%s</strong> · %s</p>" % (esc(name), esc(question)))
    return "".join(out) + "</section>"


def assessment(data, row):
    result = ask_gate.result(data, row)
    out = ['<section class="asks ask-gate"><h2>Draft check · %s</h2>' % esc(result["verdict"])]
    if result.get("reviewer"):
        out.append("<p>Independent review %s · %s</p>" % (esc(result["reviewer"]), esc(result["recommendation"])))
    for gap in result["gaps"]:
        out.append('<p class="diag">%s</p>' % esc(gap))
    if contact := result.get("first_contact"):
        out.append("<h3>First contact</h3><p>No earlier correspondence appears for this office.</p>")
        for problem in contact["problems"]:
            out.append('<p class="diag">%s</p>' % esc(problem))
        for number, names in contact["exceptions"].items():
            out.append("<p>Item %s follows a different plan. Check the private reason under %s.</p>" %
                       (esc(number), esc(", ".join(names))))
    for item in result["items"]:
        refs = item["prior"] + item["answers"] + item["held"]
        out.append('<details><summary>Item %s · %s · specificity %s/4 · %d possible overlaps</summary>' %
                   (esc(item["number"]), esc(item.get("verdict", "Unchecked")), esc(item.get("specificity", "–")), len(refs)))
        for label, field in (("Open question", "purpose"), ("Custodian", "custodian"), ("Record", "record"),
                             ("From", "from"), ("Through", "through"), ("Earlier", "earlier"),
                             ("Remaining gap", "reason"), ("Excluded", "exclude")):
            if item.get(field):
                out.append("<p><strong>%s</strong> %s</p>" % (label, esc(item[field])))
        for problem in item.get("problems", []):
            out.append('<p class="diag">%s</p>' % esc(problem))
        if item.get("paused"):
            out.append('<p class="diag">On hold · %s</p>' % esc(" · ".join(item["paused"])))
        if refs:
            out.append("<p>Check against %s</p>" % esc(" · ".join(refs)))
        out.append("</details>")
    return "".join(out) + "</section>"


def beside(row, data):
    if data:
        try:
            key = ledger.custodian(data, row)
        except ledger.ERRORS:
            return '<p class="diag">Verify the office responsible for this request.</p>'
        if key in data["agencies"]:
            return ('<div class="ask-pair"><section><h2>Draft · revision %s</h2><p class="ask-text">%s</p></section>'
                    '%s</div>' % (esc(row["revision"]), esc(row["body"]), panel(data, key)))
    return '<p class="diag">Agency history is missing. <a href="/asks">Check the ask ledger</a>.</p>'


def serve(handler):
    args = parse_qs(handler.path.partition("?")[2], keep_blank_values=True)
    if args and (set(args) != {"agency"} or len(args["agency"]) != 1):
        handler._fail(400)
        return True
    data = handler.options["source"].ask_history()
    out = ["<h1>Ask ledger</h1>"]
    if not data:
        out.append('<p class="diag">History is unavailable. Refresh the mail and records evidence.</p>')
    elif args:
        key = args["agency"][0]
        if key not in data["agencies"]:
            handler._fail(404)
            return True
        out.append(panel(data, key))
    else:
        out.append("<p>Choose an agency to read its correspondence across all requests.</p><ul>")
        for key, agency in sorted(data["agencies"].items(), key=lambda item: item[1]["name"]):
            out.append('<li><a href="/asks?agency=%s">%s</a> · %d asks · %d messages%s</li>' %
                       (quote(key, safe=""), esc(agency["name"]), len(agency["asks"]), len(agency["messages"]),
                        " · Incomplete" if ledger.gaps(data, key) else ""))
        out.append("</ul>")
    handler._send(200, console_layout.shell("Ask ledger", "".join(out), "Ask ledger", page_style=STYLE))
    return True
