"""Private, read-only agency correspondence and the cited questions we have already asked."""
import re
from datetime import date
from urllib.parse import parse_qs, quote

from . import ask_gate, ask_ledger as ledger, console_layout, meeting_claims
from .outcomes.reading import esc

PATHS = ("/asks",)
NAV = ("Past requests", 31)
STATUS = {"produced": "Records provided", "answered": "Answered", "denied": "Denied",
          "no-records": "No records found", "closed": "Closed", "pending": "Waiting for a reply"}
# AGE-3184 census 12-17: a question with no answer on record, or with answers that disagree or are not checked against
# a page, read "Outcome unknown". Plain words; the reference stays in the item's Technical details box.
NO_CLEAR_ANSWER = "No clear answer on record"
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
.asks a,.ask-jump,.ask-link{display:inline-block;min-height:44px;padding:.6rem 0}
.ask-pair{display:grid;gap:1rem;align-items:start}.ask-pair>*{min-width:0}
.ask-text{margin:0;line-height:1.6}.ask-pair>.asks{font-size:1rem}
@media(min-width:58rem){
 .ask-jump{display:none}
 main:has(.ask-pair){max-width:78rem}.ask-pair{grid-template-columns:1.1fr 1fr}
 .ask-pair>.asks{position:sticky;top:1rem;max-height:80vh;overflow:auto}}
"""


def _messages_link(messages):
    return "Past messages (%d)" % len(messages)


def _checked(stamp):
    # In words, with no zone code ("PST") and no leading zeros (AGE-3184); the time is the register's own calendar.
    try:
        local = ledger.mailbox_time(stamp)
        return "Mail checked %s at %d:%02d %s" % (console_layout.day(local), local.hour % 12 or 12, local.minute,
                                                  "AM" if local.hour < 12 else "PM")
    except (ValueError, TypeError, OverflowError):
        return "Last mail check unknown"


# Plain words for what was said at meetings (AGE-3184, G 12-12: no codes). The claim's reference and raw fields stay
# in the private model; the page names the meeting record, the place in it and what our records show.
SOURCE_WORDS = {"transcript": "Meeting recording", "minutes": "Minutes", "staff report": "Staff report",
                "slides": "Slides"}
FINDING_WORDS = {"SUPPORTED": "our records back this up", "CONTRADICTED": "our records say otherwise",
                 "UNSUPPORTED": "our records do not back this up"}
CLAIMS_HEAD = "What was said at public meetings that this question checks"
# A claim named by a short code ("SM06", "c-12") rather than words; its name is not shown (AGE-3184).
CLAIM_CODE = re.compile(r"[A-Za-z]{0,3}(?: [A-Za-z]{1,2})? ?\d{1,4}[A-Za-z]?")  # "AB06", "SM6a", "MB C122" (MB-C122)


# What the letter check found wrong with one numbered item (ask_gate._item and screen), as G reads it (AGE-3184).
# ask_gate keeps its short notes; an unmapped note is shown as written.
ITEM_PROBLEMS = {
    "missing open strategy question": "Link this item to one of our open questions.",
    "wrong or missing custodian": "Name the right records office for this item.",
    "name a record in this item": "Name the record you want in this item.",
    # ask_gate also gives this note when both dates are real but out of order or not the period the letter names.
    "missing or invalid period": "Give this item a start date and an end date, start first, and use the same "
                                 "dates in the letter.",
    "narrow the scope": "This item asks for too much. Ask for less.",
    "keep the campaign purpose in the private brief": "Take out why we want the records. Keep that in our own notes.",
    "overlaps earlier evidence": "We may have asked this before or already have these records. Check the earlier "
                                 "questions and answers first.",
    "cite the earlier item and explain the remaining gap": "Say which earlier question this follows and what is still "
                                                           "missing.",
    "earlier item has a disposition": "The earlier question is already settled. Ask a new question instead.",
    "cited item differs from the overlap": "This item names one earlier question but repeats another. Check which one.",
    "unchanged repeat": "This asks the same thing as the earlier question. Change it or take it out.",
    "exclude the records already held": "Leave out the records we already have.",
    "missing NEW or FOLLOW-UP verdict": "Mark this item as a new question or a follow-up.",
    "strategy question is on hold": "This question is on hold. Leave it out for now.",
}


def _date_words(iso):
    try:
        day = date.fromisoformat(iso)
    except (TypeError, ValueError):
        return "an unknown date"
    return "%s %d, %d" % (day.strftime("%b"), day.day, day.year)


def _day(value):
    """A letter item's start or end date in words; anything that is not a date is shown as written."""
    words = _date_words(value)
    return value if words == "an unknown date" else words


def _place(source, locator):
    if source == "transcript":
        return "%s into the recording" % locator
    page = re.fullmatch(r"(p\. ?|page |slide )(\d+)", locator or "", re.I)
    if not page:
        return "place not recorded"
    return ("slide " if page[1].lower().startswith("slide") else "page ") + page[2]


def _words(name):
    return name.replace("-", " ").replace("_", " ")


def _refs(text):
    return '<details class="tech"><summary>Technical details</summary><small>%s</small></details>' % esc(text)


# A mailbox reference such as "INBOX:8" or "Sent:5#5" (ask_ledger message cites, ask_gate prior refs).
MAIL_CODE = r"\b(?:INBOX|Sent):\d+(?:#\d+)?\b"
# One reference in a sentence, with the article before it and the item it points at: "the INBOX:8", "Sent:5#2",
# "Sent:5 item 2".
_MAIL_REF = re.compile(r"(?:\b(?P<article>[Tt]he|[Oo]ur|[Aa]n?)\s+)?\b(?P<cite>(?P<folder>INBOX|Sent):\d+)\b"
                       r"(?:#(?P<hash>\d+)\b|\s+item\s+(?P<item>\d+)\b)?")


def _mail_days(messages):
    """Each message's day in words by its cite ("INBOX:8" -> "Mar 2"), for the office's messages on record."""
    days = {}
    for msg in messages if isinstance(messages, list) else ():
        try:
            day = date.fromisoformat(msg["date"])
        except (KeyError, TypeError, ValueError):
            continue
        if isinstance(msg.get("cite"), str):
            days[msg["cite"]] = "%s %d" % (day.strftime("%b"), day.day)
    return days


def _no_mail_codes(text, messages=None):
    """A letter item's own words without mailbox references (AGE-3184 census 12-16: an item's "Why we ask" named a
    reply followed by "(INBOX:<number>)"). A reference in brackets is dropped, the sentence already names the
    message. One left in the sentence names the message by its day, from the office's messages on record: "the Dec
    15 reply" (from the office) or "our Dec 14 letter", and "Sent:5 item 2" or "Sent:5#2" reads "item 2 of our Dec 14
    letter". AGE-3184 live census 12-17: each read "a message", so G saw "a message repeated the a message portal
    link". A message not on record is "a reply" or "our letter". The caller keeps the words as written in Technical
    details."""
    text = re.sub(r"\s*\(\s*%s(?:\s*[,;]\s*%s)*\s*\)" % (MAIL_CODE, MAIL_CODE), "", text)
    days = _mail_days(messages)

    def name(match):
        ours = match["folder"] == "Sent"
        day = days.get(match["cite"])
        words = (day + " " if day else "") + ("letter" if ours else "reply")
        article = "our" if ours else "the" if day else "a"
        if not ours and not day and match["article"] and match["article"].lower() == "the":
            article = "the"  # "the INBOX:8" of a message not on record: "the reply", not "a reply"
        item = match["hash"] or match["item"]
        out = ("item %s of %s %s" % (item, article, words)) if item else "%s %s" % (article, words)
        start = text[:match.start()].rstrip()
        capital = (match["article"] or "")[:1].isupper() or not start or start.endswith((".", "!", "?"))
        return out[0].upper() + out[1:] if capital else out

    return _MAIL_REF.sub(name, text)


def _held(agency):
    """What the ledger holds for one office in the list: only counts above zero (AGE-3184 census 12-16: "0 questions ·
    0 messages" and "0 questions · 2 messages"); with neither, one plain line about questions and messages only. It
    never says "nothing on record": an office can hold received files with no question or message, and an office not
    fully checked may have messages we have not found. The office's own page is unchanged."""
    n, m = len(agency["asks"]), len(agency["messages"])
    parts = (["%d question%s" % (n, "" if n == 1 else "s")] if n else []) + (
        ["%d message%s" % (m, "" if m == 1 else "s")] if m else [])
    return " · ".join(parts) or "No questions or messages found"


def _claim(ref, claim):
    # data-claim keeps the exact reference for checking which claim is shown; it is not visible text.
    topic = _words(ref.replace("/", "#").rpartition("#")[2])
    # AGE-3184 live census 12-15: some offices name their claims by code ("AB06: Meeting recording, ..."). A code
    # tells G nothing, and the heading above already says what these lines are, so the line starts with the source.
    lead = "" if CLAIM_CODE.fullmatch(topic) else topic.capitalize() + ": "
    if "finding" not in claim:
        # A recorded search found no claim that qualified. Something may still have been said (too vague to
        # compare, say), so never read this as "nothing was said".
        words = "we found no clear claim about this in the meetings we checked, through %s." % _date_words(claim["date"])
        return '<p data-claim="%s">%s</p>' % (esc(ref), esc(lead + words if lead else words[0].upper() + words[1:]))
    return '<p data-claim="%s">%s%s, %s, %s. %s.</p>' % tuple(map(esc, (
        ref, lead, SOURCE_WORDS.get(claim["source"], "Meeting record"), _date_words(claim["date"]),
        _place(claim["source"], claim["locator"]),
        FINDING_WORDS.get(claim["finding"], "not compared with our records yet").capitalize())))


SHOWN = 5


def _newest(items, many):
    """The newest SHOWN items open, the rest in one closed box that says how many (AGE-3184 live census 12-15: 25
    questions and 40 messages listed open on a letter's page, one row each, before the open questions)."""
    if len(items) <= SHOWN + 1:  # a box for one more row saves nothing
        return "".join(items)
    return "".join(items[:SHOWN]) + '<details class="older"><summary>Show %d older %s</summary>%s</details>' % (
        len(items) - SHOWN, many, "".join(items[SHOWN:]))


STILL_TO_CHECK = re.compile(r"Messages still to check for this office · (\d+)")
UNREAD_NUMBERS = re.compile(r".+ · ambiguous numbering")


def gap_words(gap):
    """A history problem as G reads it. AGE-3184 census 12-17: Home, Approve and the letter page read "Messages still to
    check for this office · 4" (a label with a count) and a message with unclear numbering read "<mail code> · ambiguous
    numbering". That message may be one of ours (Sent mail) or the agency's own quoted or restated letter (RETURN
    #2588), so the sentence does not say whose it is; the code stays in the ledger. Display only: the ledger and the
    letter check keep their own text."""
    match = STILL_TO_CHECK.fullmatch(gap) if isinstance(gap, str) else None
    if match:
        count = int(match[1])
        return "%d message%s from this office still to check." % (count, "" if count == 1 else "s")
    if isinstance(gap, str) and UNREAD_NUMBERS.fullmatch(gap):
        return UNREAD_NUMBERS_WORDS
    return gap


UNREAD_NUMBERS_WORDS = "We could not read how the items are numbered in one message in this office's history."


def panel(data, key, jump=True, said="", name=None):
    """The office's history. ``jump`` adds the link down to its messages; the letter's page has that link on the
    letter itself, so it passes False and the link is offered once (AGE-3184 live census 12-15). ``said`` is the
    draft check shown on the same page: a history problem it already shows word for word is not shown again.
    ``name``: the office as the Agencies list names it (AGE-3184), else the mail history's own name."""
    agency = data["agencies"][key]
    asks, messages = agency["asks"], agency["messages"]
    out = ['<section class="asks" id="office-history" aria-label="Prior correspondence" tabindex="0">',
           '<a href="/asks">All agencies</a><h2>%s</h2>' % esc(name or agency["name"]),
           '<small>%s</small>' % esc(_checked(data["synced"]))]
    for gap in ledger.gaps(data, key):
        line = '<p class="diag">%s</p>' % esc(gap_words(gap))
        if line not in said:  # AGE-3184 live 12-15: "Some files still need to be checked." twice on a held letter
            out.append(line)
    vendors = data.get("strategy", {}).get("vendors", {}).get(key)
    if vendors:
        out.append("<p>Plate-reader vendor in our records · %s</p>" % esc(
            "Not known" if vendors[0]["vendor"] == "unknown" else " · ".join(v["name"] for v in vendors)))
    if asks and messages and jump:
        out.append('<br><a href="#past-messages">%s</a>' % esc(_messages_link(messages)))
    if not asks and not messages:
        # AGE-3184 live census 12-15: a first letter's office read "Questions we asked · 0", "No numbered questions in
        # the available history.", "Messages · 0", "No messages in the available history.": one fact, said once.
        out.append("<p>No earlier questions or messages for this office.</p>")
        return "".join(out + _open_questions(data, key, said)) + "</section>"
    out.append("<h3>Questions we asked · %d</h3>" % len(asks))
    if not asks:
        out.append("<p>No numbered questions in the available history.</p>")
    sources = {m["cite"]: SECONDARY[m["type"]] for m in messages if m["type"] in SECONDARY}
    items = []
    for ask in reversed(asks):
        refs = " · ".join([ask["id"], *ask["refs"]])
        source = sources.get(ask["cite"])
        # The request and filing references are codes; they sit in a closed box for checking (AGE-3184).
        items.append('<details><summary><strong>Item %s</strong> · %s<br><small>%s</small></summary>%s<p>%s</p>%s'
                     '</details>' % (esc(ask["number"]), esc(STATUS.get(ask["status"], NO_CLEAR_ANSWER)),
                                     esc(_day(ask["date"])), "<p>%s.</p>" % esc(source) if source else "", esc(ask["text"]),
                                     _refs("Request %s · %s" % (ask["request"], refs))))
    out.append(_newest(items, "questions"))
    out.append('<h3 id="past-messages">Messages · %d</h3>' % len(messages))
    if not messages:
        out.append("<p>No messages in the available history.</p>")
    items = []
    for msg in reversed(messages):
        label = sources.get(msg["cite"], "Sent" if msg["type"] == "sent context" else msg["type"].capitalize())
        items.append('<details><summary>%s · %s</summary><p>%s</p>%s</details>' % (
            esc(_day(msg["date"])), esc(label), esc(msg["text"]), _refs("Request %s · %s" % (msg["request"], msg["cite"]))))
    out.append(_newest(items, "messages"))
    return "".join(out + _open_questions(data, key, said)) + "</section>"


def _open_questions(data, key, said=""):
    # Open questions sit folded with a count; " · internal only" is gone (the page is private already; AGE-3184 live
    # census 12-15). AGE-3184 census 12-16: on a letter's page the box listed again, word for word, the questions the
    # letter's items already show above it. ``said`` is that draft check: an open question it already shows, with
    # every meeting claim the box would list under it, is not listed again; the box then counts only the others
    # ("Other open questions"), or is left out. Questions on hold are never in a letter, so they always stay.
    out = []
    for group, label in (("questions", "Open questions"), ("holds", "Questions on hold")):
        questions = data.get("strategy", {}).get(group, {}).get(key, {})
        if not questions:
            continue
        rows, shown = [], 0
        for name, question in questions.items():
            claims = [_claim(ref, claim) for ref, claim in meeting_claims.registry(data["strategy"], key).items()
                      if name in claim["questions"]]
            if (group == "questions" and said and "<strong>Open question</strong> %s</p>" % esc(question) in said
                    and all(line in said for line in claims)):
                shown += 1
                continue
            rows.append("<p>%s</p>%s" % (esc(question), "".join(claims)))
        if rows:
            out.append('<details class="open-questions"><summary>%s · %d</summary>%s</details>' % (
                "Other open questions" if shown else label, len(rows), "".join(rows)))
    return out


def hold_reason(data, row):
    """(heading, one plain sentence) for a letter the check could not rate. ask_gate.result gives one general note
    for all of these; G needs to know which it is and whether anything waits on him (AGE-4824, live 12-14)."""
    from .console_page_approve import RECORDED

    if row.get("status") != "pending":
        return CHECK["HOLD"], "This letter is no longer waiting for your decision."
    unverified = row.get("approval_unverified")
    if unverified == "untrusted":  # verification ran and failed (a changed key or a forged signature), never G's approval
        return "Approval not confirmed", ("An approval is on record, but we could not confirm it came from you, so it "
                                          "was not used. To approve this letter, edit it first.")
    if unverified:  # "unavailable" (or a newer marker): not verified at all, so its origin is unknown, never "yours"
        return "Approval not checked", ("An approval is on record, but the system cannot check whether it came from "
                                        "you, so it is not used yet.")
    if row.get("pending_apply") in RECORDED - {"pending apply: edit_click_approve"}:
        return "Waiting for a check", "Your approval is saved. The system has not checked it yet. Nothing for you to do now."
    if row.get("edit_pending"):
        what = "edit and approval are" if row.get("pending_apply") == "pending apply: edit_click_approve" else "edit is"
        return "Waiting for a check", ("Your %s saved but not used yet. If you changed the words, an independent reader "
                                       "checks the new letter before it can go. Nothing for you to do now." % what)
    try:
        review = data["reviews"].get(row["id"])
        # A letter with no recorded check still gets a reading from ask_gate.check (its own "agency" result), so a
        # missing entry means attach could not read the brief or check this row: unknown, never "nobody checked".
        if not review:
            return CHECK["HOLD"], ("We could not read the independent check of this letter, so it cannot be approved "
                                   "yet.")
        key = ledger.custodian(data, row)
        if review.get("agency") != key or review.get("basis") != ask_gate.basis(data, row, key):
            return CHECK["HOLD"], ("The letter or the records behind it changed after the independent check. It needs "
                                   "a new check before you can approve it. Nothing for you to do now.")
    except ledger.ERRORS:
        pass
    return CHECK["HOLD"], "We could not check this letter against past messages, so it cannot be approved yet."


REPLACED = "A later letter replaced this draft. Nothing to do."


def replaced(data, row):
    """The campaign notes mark this exact revision replaced (ask_gate's own rule). AGE-3184 census 12-17: such a draft
    read "A later letter replaced this draft. Keep it in history." on Home, then on its page "Not ready to approve yet"
    over that line and "An independent reader needs to check this draft and its sources.", as if G should act or wait.
    It never goes out, so the console says so once and asks nothing. The gate's hold is unchanged."""
    try:
        return bool(ask_gate._superseded(data, row))
    except (KeyError, TypeError, AttributeError):
        return False  # no notes read: never claimed replaced


def why_held(data, row):
    """One plain sentence: why this pending letter is not offered for approval (the first thing the card would say)."""
    if replaced(data, row):
        return REPLACED
    try:
        result = ask_gate.result(data, row)
    except ledger.ERRORS:
        return hold_reason(data, row)[1]
    if result["verdict"] == "HOLD" and "agency" not in result:
        return hold_reason(data, row)[1]
    if result["gaps"]:
        return gap_words(result["gaps"][0])
    if result["verdict"] == "FIX":
        return "The letter needs changes. Open it to see what to fix."
    return "The letter check has not cleared it yet. Open it to see why."


HELD_PAGE = re.compile(r"(.+) p\.\d+")  # a matched page of a file we hold: "<file> p.<n>"


def _held_words(held):
    """How many records we already have that look like an item, in words. The matches are pages ("<file> p.<n>");
    AGE-3184 census 12-16: "223 records we already have" were pages, 200 of them from one file. When several matched
    pages share a file they are counted by file. If any match is not a page, every match counts as one record, as
    before."""
    held = set(held)  # the same page matched twice is one page
    pages = [HELD_PAGE.fullmatch(ref) if isinstance(ref, str) else None for ref in held]
    files = {page.group(1) for page in pages if page}
    # Any match that is not a page ("invoice" beside "f1 p.1", "f1 p.2") keeps the plain record count for them all.
    if not all(pages) or len(files) == len(held):
        return "%d record%s we already have" % (len(held), "" if len(held) == 1 else "s")
    if len(files) == 1:
        return "%d pages of 1 file we already have" % len(held)
    return "pages from %d files we already have" % len(files)


def assessment(data, row, why=False):
    """The letter check box. why: the status line above already says "Not ready to approve yet.", so a hold is headed
    "Why not yet" rather than "Draft on hold" (said once). Other headings ("Changes needed", "Waiting for a check")
    add news and stay."""
    result = ask_gate.result(data, row)
    heading, gaps = CHECK.get(result["verdict"], "Draft on hold"), result["gaps"]
    if result["verdict"] == "HOLD" and "agency" not in result:
        # ask_gate.result's general fallback (no review read): say which case it is instead.
        heading, reason = hold_reason(data, row)
        gaps = [reason]
    if why and heading == CHECK["HOLD"]:
        heading = "Why not yet"
    if replaced(data, row) and result["verdict"] == "HOLD":
        # A replaced draft: the status line above says it once (console_review); this box only names the case. Its
        # other reasons and items do not apply to a letter that will not go out; they stay in the closed details box.
        others = "".join('<p class="diag">%s</p>' % esc(gap_words(gap)) for gap in gaps
                         if gap not in ask_gate._superseded(data, row))
        return ('<section class="asks ask-gate"><h2>Replaced by a later letter</h2>'
                '<details class="ask-report tech"><summary>Review details</summary><p>Draft check · %s</p>%s'
                '</details></section>' % (esc(result["verdict"]), others))
    out = ['<section class="asks ask-gate"><h2>%s</h2>' % heading]
    # AGE-3184 census 12-16: a ready letter's box also said "Read the letter before you decide.", below the letter G
    # had just read. Its heading says it is ready; a letter that needs changes still says what to do.
    if result["verdict"] == "FIX":
        out.append("<p>Check the items below. Save any changes for a new review.</p>")
    for gap in gaps:
        out.append('<p class="diag">%s</p>' % esc(gap_words(gap)))
    contact = result.get("first_contact")
    if contact:
        # AGE-3184 live census 12-15: a first letter's page said "First contact. No earlier messages appear for this
        # office." here and "No earlier questions or messages for this office." in the office history beside it.
        # When the history says so (no questions, no messages) this box says no more; it keeps a heading only to
        # put any first-letter problems under it.
        agencies = data.get("agencies") if isinstance(data, dict) else None
        office = agencies.get(result.get("agency")) if isinstance(agencies, dict) else None
        history_says = isinstance(office, dict) and not office.get("asks") and not office.get("messages")
        said = "" if history_says else "<p>No earlier messages appear for this office.</p>"
        if said or contact["problems"]:
            out.append("<h3>First letter to this office</h3>" + said)
        for problem in contact["problems"]:
            out.append('<p class="diag">%s</p>' % esc(problem))
    for problem in result.get("vendor", []):
        out.append('<p class="diag">%s</p>' % esc(problem))
    # AGE-3184 census of main 12-16: a held letter's six items each read "Item N · Needs review · ...". When no item
    # is marked new or follow-up and none has a problem, the page says it once above them.
    unmarked = [item.get("verdict") not in ("NEW", "FOLLOW-UP") and not item.get("problems")
                for item in result["items"]]
    all_unmarked = len(unmarked) > 1 and all(unmarked)
    if all_unmarked:
        out.append("<p>Every item below still needs review.</p>")
    agencies = data.get("agencies") if isinstance(data, dict) else None
    on_record = agencies.get(result.get("agency")) if isinstance(agencies, dict) else None
    messages = on_record.get("messages") if isinstance(on_record, dict) else None  # names the mail items cite
    for item in result["items"]:
        refs = item["prior"] + item["answers"] + item["held"]
        title = "Whole letter" if item["number"] == "letter" else "Item " + item["number"]
        kind = {"NEW": "New question", "FOLLOW-UP": "Follow-up"}.get(item.get("verdict"), "Needs review")
        if item.get("problems"):
            kind = "Check this item"
        parts = [] if all_unmarked else [kind]
        if refs:
            # AGE-3184 live census 12-15: a first letter's item read "Looks like 1 earlier question or answer" beside
            # "No earlier questions or messages for this office": the match was a record we already hold. Each kind
            # of match is named with its own count.
            found = ["%d %s" % (len(hits), one if len(hits) == 1 else many)
                     for hits, one, many in ((item["prior"], "earlier question", "earlier questions"),
                                             (item["answers"], "earlier answer", "earlier answers"))
                     if hits]
            if item["held"]:
                found.append(_held_words(item["held"]))
            parts.append("Looks like " + (" and ".join([", ".join(found[:-1]), found[-1]]) if len(found) > 1
                                          else found[0]))
        out.append('<details><summary>%s</summary>' % " · ".join([esc(title)] + parts))
        # AGE-3184 live 12-15: "4 of 4 required details" told G nothing to do; a missing detail is already named
        # below in words ("Name the record you want in this item."), so the count is not shown.
        for label, field in (("Open question", "purpose"), ("Office", "custodian"), ("Record", "record"),
                             ("From", "from"), ("Through", "through"), ("Why we ask", "reason"),
                             ("Leaves out", "exclude")):
            if item.get(field):
                value = _day(item[field]) if field in ("from", "through") else _no_mail_codes(item[field], messages)
                out.append("<p><strong>%s</strong> %s</p>" % (label, esc(value)))
                if value != item[field] and field not in ("from", "through"):
                    out.append(_refs("%s as written: %s" % (label, item[field])))
        if item.get("earlier"):
            # The earlier question is named by its filing reference, a code: kept for checking only (AGE-3184).
            out.append("<p>Follows up an earlier question.</p>" + _refs("Earlier question " + item["earlier"]))
        if item.get("claims"):
            out.append("<strong>%s</strong>" % CLAIMS_HEAD)
            claims = meeting_claims.registry(data["strategy"], result["agency"])
            out.extend(_claim(ref, claims[ref]) for ref in item["claims"] if ref in claims)
        for problem in item.get("problems", []):
            out.append('<p class="diag">%s</p>' % esc(ITEM_PROBLEMS.get(problem, problem)))
        if item.get("paused"):
            out.append('<p class="diag">On hold: it matches a question we are holding back (%s).</p>' % esc(
                ", ".join(map(_words, item["paused"]))))
        if refs:
            # The matches are filing references; the summary line already counts them (AGE-3184).
            out.append(_refs("Compare with " + " · ".join(refs)))
        out.append("</details>")
    # SEND is the reviewer's assessment of the text. Never present it as an instruction to send. The review codes and
    # the reviewer's reference stay in this box for checking, kept apart from G's plain reading (AGE-3184).
    out.append('<details class="ask-report tech"><summary>Review details</summary><p>Draft check · %s</p>' %
               esc(result["verdict"]))
    if result.get("reviewer"):
        out.append("<p>Independent review %s · %s</p>" % (esc(result["reviewer"]), esc(result["recommendation"])))
    if contact:
        for number, names in contact["exceptions"].items():
            out.append("<p>Item %s follows a different plan. Check the private reason under %s.</p>" %
                       (esc(number), esc(", ".join(names))))
    return "".join(out) + "</details></section>"


def beside(row, data, edit="", check="", said=None, act="", name=None):
    """The letter beside the office's history. ``edit`` (the page's Edit draft link, when it can be edited) sits on
    the letter itself, so G reads it and taps Edit in one place (AGE-3184). ``check`` (the draft check of a letter
    ready to approve) follows the letter in the same column, so on a phone it comes before the office's history.
    ``said`` is the draft check when the page shows it elsewhere (a held letter shows it first); default ``check``.
    ``act`` (who it goes to and the Approve button) follows the check in the same column, so G approves right after
    reading, not after the office's history; it is used only when the history is shown beside the letter.
    ``name``: the office's heading in the history (see panel())."""
    said = check if said is None else said
    if data:
        try:
            key = ledger.custodian(data, row)
        except ledger.ERRORS:
            return '<p class="diag">Verify the office responsible for this request.</p>' + check
        if key in data["agencies"]:
            # AGE-4824: the phone link said "Read past requests and replies" but landed on the questions; the
            # messages needed a second jump. It now names what it opens, with the count.
            messages, asks = data["agencies"][key]["messages"], data["agencies"][key]["asks"]
            jump = (('#past-messages', _messages_link(messages)) if messages
                    else ('#office-history', "Past questions (%d)" % len(asks)) if asks else None)
            # AGE-3184 live census 12-15: a first letter offered "Past questions (0)", a link to nothing.
            # The messages link is the only one on the page (the history beside it has none), and on a wide screen
            # the messages can sit far down the history pane, so it stays visible at every width ("ask-link");
            # the questions link only matters on a phone, where the history is below the letter ("ask-jump").
            return ('<div class="ask-pair"><section><h2>Draft letter</h2>%s'
                    '<p class="ask-text">%s</p>%s%s%s</section>%s</div>' % (
                        '<a class="%s" href="%s">%s</a>' % (
                            "ask-link" if jump[0] == "#past-messages" else "ask-jump", jump[0], esc(jump[1]))
                        if jump else "",
                        esc(row["body"]), "<p>%s</p>" % edit if edit else "", check, act,
                        panel(data, key, jump=False, said=said, name=name)))
    return '<p class="diag">Agency history is missing. <a href="/asks">Check past requests</a>.</p>' + check


def serve(handler):
    args = parse_qs(handler.path.partition("?")[2], keep_blank_values=True)
    if args and (set(args) != {"agency"} or len(args["agency"]) != 1):
        handler._fail(400)
        return True
    data = handler.options["source"].ask_history()
    from .console_page_facts import list_names  # AGE-3184: each office as the Agencies list names it (display only)
    names = list_names(handler.options.get("project"), handler.options.get("run_id")) if data else {}
    out = ["<h1>Review past requests</h1>"]
    if not data:
        out.append('<p class="diag">History is unavailable. Check for missing messages or files before drafting.</p>')
    elif args:
        key = args["agency"][0]
        if key not in data["agencies"]:
            handler._fail(404)
            return True
        out.append(panel(data, key, name=names.get(key)))
    else:
        out.append('<p>Choose an agency to see what we asked and how it replied.</p>')
        # AGE-3184 live census 12-15 14:15: 17 of 21 lines then ended " · Not fully checked yet". The offices with
        # their own unchecked files or messages are listed under one heading that says it once; the rest follow
        # under "Other offices". Each office's page lists each reason.
        fresh = data["healthy"] is True and ledger.fresh(data["synced"])
        if not fresh:
            out.append('<p class="diag">The last mail check did not finish or is too old, so any office below may be '
                       'missing messages.</p>')
        offices = sorted(((k, dict(a, name=names.get(k) or a["name"])) for k, a in data["agencies"].items()),
                         key=lambda item: item[1]["name"])
        unchecked = [(k, a) for k, a in offices if a["gaps"]]
        others = [(k, a) for k, a in offices if not a["gaps"]]
        # AGE-3184 census 12-16: "Not fully checked yet: 17" did not say 17 of what. The count comes first, with its
        # noun: "17 offices not fully checked yet". AGE-3184 census 12-17: the rest read "4 other offices", which
        # did not say what they were; after a fresh, finished mail check they are "4 offices fully checked". After
        # an old or unfinished check (the line above says any office may be missing messages) they stay "other".
        rest = "%d %s fully checked" if fresh else "%d other %s"
        for heading, group in (("%d %s not fully checked yet", unchecked), (rest, others)):
            if not group:
                continue
            if unchecked:  # with no unchecked office there is one plain list and no heading
                out.append("<h2>%s</h2>" % (heading % (len(group), "office" if len(group) == 1 else "offices")))
            out.append('<ul class="ask-list">')
            for key, agency in group:
                out.append('<li><a href="/asks?agency=%s"><strong>%s</strong><small>%s</small></a></li>'
                           % (quote(key, safe=""), esc(agency["name"]), esc(_held(agency))))
            out.append("</ul>")
    handler._send(200, console_layout.shell(NAV[0], "".join(out), NAV[0], page_style=STYLE))
    return True
