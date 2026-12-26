"""Shared, asset-free layout for the private records console."""
import urllib.parse
from datetime import datetime
from zoneinfo import ZoneInfo

from .outcomes.reading import esc

# The line at the top of every console page (AGE-3184): the same meaning as the reports' upper-case
# "PRIVATE — REVIEW REQUIRED — NOT FOR PUBLICATION", in plain words and not shouted.
NOTICE = "Private. Do not share or publish anything on this page."

# A fresh visit to / can open a letter. Home always asks for the overview, even without browser headers.
OVERVIEW = "/?view=all"
LINKS = (("Home", OVERVIEW), ("Requests", "/board"), ("Approve", "/approve"), ("Messages", "/timeline"))
TASK_LINKS = (("Home", OVERVIEW), ("Agencies", "/board"), ("Approve", "/approve"), ("Findings", "/findings"))
MORE = (("Settings", "/settings"), ("Calendar", "/calendar"), ("Library", "/documents"),
        ("What needs attention", "/oversight"),
        ("Public updates", "/public-updates"), ("Packets", "/packets"), ("OCR pages", "/ocr-review"), ("Finding review", "/findings/review"), ("Automation", "/automation"), ("Jobs", "/jobs"),
        ("Drafts and next steps", "/next-steps"))
# The System menu names each page by the heading G lands on, so the tap and the page agree.
MENU_NAMES = {"/documents": "Documents", "/ocr-review": "Check scanned pages", "/next-steps": "Next steps",
              "/timeline": "What happened", "/changes": "What changed", "/findings/review": "Review findings",
              "/packets": "Update packets", "/oversight": "What needs attention"}
# Colours and type follow the pilot's public campaign site: ink, cream, paper, coral and mint (AGE-894).
# The brand line stays campaign-neutral: this engine renders any organizer's campaign.
STYLE = """
:root{--ink:#092b2d;--cream:#fff8ec;--paper:#f3eee4;--coral:#b83d2c;--mint:#9edfd3;--muted:#4d6060;
    --line:rgba(9,43,45,.16);--card:#fffdf8}
*{box-sizing:border-box}body{margin:0;padding:0 0 2rem;background:var(--cream);color:var(--ink);
    font:17px/1.55 "IBM Plex Sans",system-ui,-apple-system,"Segoe UI",sans-serif}
body>header{background:var(--ink);color:var(--cream);padding:.75rem 1rem .6rem}
body>header::before{content:"Campaign console";display:block;font-weight:700;font-size:1.15rem;
    letter-spacing:.01em}
body>header .notice{margin:0;color:#ffab9f;font-size:.7rem;font-weight:700;letter-spacing:.04em}
.data-age{padding:.35rem 1rem;font-size:.85rem;color:var(--muted);background:var(--paper);border-bottom:1px solid var(--line)}
.skip{position:absolute;left:-999px;display:inline-flex;align-items:center;min-height:44px}.skip:focus{position:static}
.scroll{overflow-x:auto;max-width:100%}
.tabs{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));position:relative;z-index:2;
    background:var(--card);border-block:1px solid var(--line);margin:0 0 1rem}
.tabs>a,.tabs summary{display:flex;align-items:center;justify-content:center;min-height:64px;text-align:center;
    font-weight:650;overflow-wrap:anywhere;text-decoration:none;color:var(--ink)}
.tabs summary{cursor:pointer;list-style:none}.tabs summary::-webkit-details-marker{display:none}
.tabs>a[aria-current=page],.tabs>a:hover,.tabs summary:hover,.tabs details[open]>summary{background:var(--mint)}
.tabs :focus-visible{outline-offset:-4px}
.tab-menu{position:absolute;right:0;top:100%;width:min(24rem,100%);max-height:60vh;overflow:auto;overscroll-behavior:contain;
    background:var(--card);border:1px solid var(--line);border-radius:.75rem;box-shadow:0 .4rem 1rem #0002}
.tab-menu a{display:flex;align-items:center;min-height:44px;padding:.3rem .75rem;border-bottom:1px solid var(--line)}
main{min-width:0;overflow-wrap:anywhere;max-width:52rem;margin:0 auto;padding:0 1rem}a{color:var(--ink)}
a[aria-current=page]{font-weight:700}h1{font-size:1.75rem;line-height:1.2;margin:.5rem 0 .75rem}
h2{font-size:1.2rem;margin:1.5rem 0 .5rem}main>section,main>details{margin-block:1rem}
table{width:100%;border-collapse:collapse}th,td{padding:.35rem .5rem;text-align:left;vertical-align:top;
border-bottom:1px solid var(--line);overflow-wrap:anywhere}pre,code,q{white-space:pre-wrap;overflow-wrap:anywhere}
.overdue{color:var(--coral);font-weight:700}.muted{color:var(--muted)}
.diag{border-left:4px solid var(--coral);padding:.5rem .75rem;background:var(--paper);border-radius:0 .5rem .5rem 0}
textarea,input[type=text]{width:100%;font:inherit;border:1px solid var(--line);border-radius:.5rem;padding:.5rem;
    background:white;color:var(--ink)}
button{min-height:48px;padding:.6rem 1.1rem;font:inherit;font-weight:650;border-radius:.6rem;border:0;
    background:var(--ink);color:var(--cream);cursor:pointer}button:hover{background:#0f3d40}
button:disabled{background:var(--paper);color:var(--muted);cursor:not-allowed}
.draft{border:1px solid var(--line);border-radius:.75rem;background:var(--card);padding:.75rem 1rem;margin:.75rem 0}
:focus-visible{outline:3px solid var(--coral)}
details>summary{cursor:pointer;font-weight:650}
""" + (
    # AGE-3184 colon-wrap census of main 12-18 (throwaway copy, GET only, 390 px): a line that starts with an office's
    # name as its link ("<office>: waiting 9 hours.") put a long name in its own box, so the ":" or "." after it began
    # the next line (Home 18 lines, What needs attention 16). On a .named line the name flows as words, the mark stays
    # after it, and the padding keeps the name a 44 px tap target with the line's own height around it.
    '.named>li,li.named,p.named{padding-block:.45rem}'
    '.named>li>a:first-child,li.named>a:first-child,p.named>a:first-child{display:inline;margin:0;padding-block:.7rem}\n')
# The console's one shell: every page gets this header and bar (layout.shell included). No fonts, scripts or remote icons.
TASK_STYLE = """
body>header{padding:.55rem 1rem}body>header::before{content:none}
body>header .notice{color:var(--cream);font-size:.7rem;letter-spacing:.015em;text-align:center}
body>header .notice::before{content:"";display:inline-block;width:.72em;height:.62em;margin-right:.65em;
    background:var(--mint);border-radius:.12em;box-shadow:0 -.35em 0 -.14em var(--ink),0 -.4em 0 -.04em var(--mint)}
.tabs{display:flex;flex-wrap:wrap}
.tabs>a,.tabs .more{flex:1 0 18%;min-width:max-content}
.tabs>a,.tabs summary{gap:.45rem}.tabs summary{height:100%}.tabs svg{flex:none;color:inherit}
.tab-menu{padding:.35rem .6rem .65rem;width:min(27rem,100%)}
.tab-menu [role=group]{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,9rem),1fr));gap:.18rem}
.tab-menu strong{grid-column:1/-1;padding:.45rem;color:var(--muted);font-size:.84rem}
.tab-menu a{background:var(--paper);border:0;border-radius:.4rem;color:var(--ink);font-size:.94rem;
    font-weight:600;line-height:1.25;text-decoration:none;overflow-wrap:anywhere;padding:.45rem .65rem}
.tab-menu a:hover,.tab-menu a:focus-visible{background:var(--mint)}
main{max-width:48rem;padding-top:.95rem;font-size:1.0625rem}
main h1{margin:0 0 .35rem;letter-spacing:-.025em;line-height:1.14;font-size:clamp(1.7rem,4vw,2.2rem)}
main h2{letter-spacing:-.01em;margin:0 0 .5rem}main p{margin:.35rem 0}
main a{display:inline-flex;align-items:center;min-width:44px;max-width:100%;margin:0;text-underline-offset:.18em}
main a,main summary{min-height:44px}main summary{padding:.65rem 0}
main :focus-visible{outline-offset:2px}
.purpose{color:var(--muted);font-size:1rem;line-height:1.45}
.task,.task-list,.run-details{margin-block:1rem;border:1px solid var(--line);border-radius:1rem;
    padding:1rem;background:var(--card)}
.task{background:#e3f5ef;border-color:#a3d3c4}
.task h2{font-size:.85rem;font-weight:700;letter-spacing:.04em;color:#24625b}
.task p{line-height:1.35;font-size:1.18rem;font-weight:650}
main .task-primary{display:flex;align-items:center;justify-content:center;gap:.75rem;min-height:52px;
    width:100%;margin:.9rem 0 0;border-radius:.7rem;background:var(--ink);color:var(--cream);
    padding:.7rem 1rem;font-weight:700;line-height:1.25;text-align:center;text-decoration:none}
.task-primary::after{content:"";width:.45em;height:.45em;transform:rotate(45deg);flex:none;
    border:solid currentColor;border-width:2px 2px 0 0}
main .task-primary:hover{background:#125653}
.task-list>details+details,.task-list>section+section{border-top:1px solid var(--line)}
.run-details{font-size:.9rem;color:var(--muted);padding:.15rem 1rem;background:transparent}
.run-details summary{color:var(--ink)}.run-details .data-age{padding:.5rem 0;background:none}
.run-details[open]{padding-bottom:1rem}
.freshness{color:var(--ink);background:#ffe4db;margin:0;padding:.6rem 1rem;border-bottom:2px solid var(--coral)}
@media(max-width:699px){
    .tabs{font-size:clamp(.75rem,3.5vw,.88rem)}
    .tabs>a,.tabs .more{flex-basis:max(18%,4.15em)}
    .tabs>a,.tabs summary{flex-direction:column;gap:.15rem;padding-inline:.12em}
    .tabs summary{padding-block:.3rem}
    .tab-menu{max-height:min(60vh,calc(100dvh - 100%))}
    html:has(.tabs .more[open]){scroll-padding-bottom:calc(5rem + 60vh + env(safe-area-inset-bottom))}
    body:has(.tabs .more[open]){padding-bottom:calc(5rem + 60vh + env(safe-area-inset-bottom))}
    main{padding-top:1rem}
    main,.task,.task-list,.run-details{padding-inline:min(1rem,4.2vw)}
}
@media(min-width:700px){
    .tabs{--menu-height:min(60vh,26rem);padding-inline:max(1rem,calc((100% - 48rem)/2));margin:0 0 1rem}
    .tabs:has(.more[open]){margin-bottom:calc(var(--menu-height) + 1rem)}
    .tabs .tab-menu{right:max(1rem,calc((100% - 48rem)/2));width:min(48rem,calc(100% - 2rem));
        max-height:var(--menu-height);display:grid;align-items:start;gap:.55rem;
        grid-template-columns:repeat(auto-fit,minmax(min(100%,12rem),1fr))}
    .tabs .tab-menu [role=group]{grid-template-columns:minmax(0,1fr)}
    main .task-primary{width:fit-content;min-width:14rem}
}
"""
# Phone layout (under 700 px): one column; every link, button, field and summary at least 44 px (about a thumb);
# tables scroll inside themselves instead of squeezing every column to one letter or widening the page.
MOBILE = (
    'html{scroll-padding-bottom:calc(5rem + env(safe-area-inset-bottom))}'
    'body{padding-bottom:calc(5rem + env(safe-area-inset-bottom))}'
    '.tabs{position:fixed;inset:auto 0 0;margin:0;padding-bottom:env(safe-area-inset-bottom);font-size:.875rem}'
    '.tab-menu{top:auto;bottom:100%;max-height:min(60vh,calc(100dvh - 5rem))}'
    'main a{display:inline-flex;align-items:center;min-height:44px;min-width:44px}'
    'main a{margin-right:.25rem}summary{min-height:44px;padding:.6rem 0}'
    'main table{display:block;overflow-x:auto;max-width:100%}th,td{overflow-wrap:break-word}'
    'input:not([type=radio]):not([type=checkbox]):not([type=hidden]):not([type=submit]),select{min-height:44px}'
    '.request-choice{display:inline-flex;align-items:center;min-height:44px;min-width:44px}'
    'input[type=radio],input[type=checkbox]{width:1.5rem;height:1.5rem}')
END = "</main></body></html>"
PLAIN = {"timeline": "the request timeline", "queue": "the list of drafts", "public": "public updates",
         "packets": "update packets", "sends": "the record of sent letters", "calendar": "the calendar",
         "waiting": "waiting on agencies", "received": "received documents", "links": "release links",
         "followup": "the follow-up dates", "tiers": "how agency replies were read", "proposals": "suggested findings",
         "response": "the agency replies", "textstate": "which documents have readable text",
         "aliases": "other names for agencies"}


# One plain sentence per internal source code: what happened and what to do (S2-02). AGE-3184 (G 12-12, system messages
# too): no code, file step, "export", "queue", "run" or "operator" in the words; the code stays with the caller's
# Technical details where it shows one.
TEAM = "Ask the team to check it."
UNAVAILABLE = {
    "missing": "It has not been made yet. If it is still missing after the next records update, ask the team to check it.",
    "schema_invalid": "It is damaged or in an old format. " + TEAM,
    "not_regular_file": "It is not a normal file, so the console will not open it. " + TEAM,
    "too_large": "It is too large for the console to open. " + TEAM,
    "run_mismatch": "It comes from a different records update than the rest of this page. " + TEAM,
    "shape_invalid": "It is damaged or in an old format. " + TEAM,
    "not_loaded": "It was not loaded on this page.",
    "register_missing": "The list of follow-up dates has not been made yet.",
    "register_invalid": "The list of follow-up dates is damaged or in an old format.",
    "register_unreadable": "The list of follow-up dates could not be read.",
    "settings_invalid": "The follow-up settings are not valid, so reminders are off.",
    "settings_not_known": "The reminder settings are not known here.",
    "queue_unavailable": "The list of drafts could not be read.",
    "queue_invalid": "The list of drafts is damaged or in an old format.",
    "queue_io": "The list of drafts could not be read.",
    # approval_queue: a writer (the console or the records runner) could not write the private list of drafts and
    # choices on them, e.g. a read-only disk. Not the mail Drafts folder, and the fix is not known from here.
    "queue_unwritable": "The list of drafts could not be saved. " + TEAM,
    "sends_unreadable": "The record of sent letters could not be read.",
    "send_results_invalid": "The record of sent letters is damaged. " + TEAM,
    "send_io": "The record of sent letters could not be read. " + TEAM,
    "packets_unreadable": "The update packets could not be read.",
    "console_model_missing": "This copy of the console does not have this. " + TEAM,
    "console_model_invalid": "This copy of the console has a damaged copy of this. " + TEAM,
    "console_model_mismatch": "This copy of the console has this from another campaign, so it is not shown.",
    "no_response_items": "The agency replies for this update have not been sorted yet.",
    "board_unreadable": "The list of agencies could not be read.",
    "calendar_unreadable": "The calendar could not be read.",
    "reminders_unreadable": "Reminder status could not be read.",
}


def reason(code):
    """Plain wording for an internal source code; an unknown code gets a generic sentence, never the code itself."""
    return UNAVAILABLE.get(code) or "It could not be read. " + TEAM


def unavailable_note(name, code):
    return "%s: unavailable. %s" % (name, reason(code))


def coded_note(name, code):
    """unavailable_note plus the code, for a Technical details box only (the words never carry it)."""
    return unavailable_note(name, code) + (" Code: %s." % code if code else "")


# Why a records update refused a saved choice, for the refusal codes console_apply.outcome writes (AGE-3184: G reads
# the reason, not "Technical details say why"). Any other code keeps that pointer; the code itself is never shown.
REFUSAL_REASONS = {
    "STALE_REVISION": "It changed after you decided. Decide again if you still want it.",
    "SIGNATURE_REFUSED": "Your approval signature could not be checked.",
    "INVALID_TRANSITION": "It was no longer at a step where this choice could be used.",
    "REFUSED phone_expired": "The phone approval ran out before the update. Tap again.",
    "REFUSED phone_replay": "This phone approval was already used. Tap again.",
    # Older records updates turned a held letter down instead of keeping it waiting (now console_apply.HELD).
    "REFUSED ask_review_required": "The letter's checks were not all clear yet. Open the draft and read its checks.",
}


def not_used(note, lead="Your last choice here could not be used."):
    """The words for a saved note "not applied: <code>" (console_journal.overlay; an off/kill note ends " (...)"):
    lead plus the reason when the code is a known one, else lead plus "Technical details say why."."""
    code = str(note or "")[len("not applied:"):].strip()
    reason = REFUSAL_REASONS.get(code) or next(
        (text for known, text in REFUSAL_REASONS.items() if code.startswith(known + " (")), None)
    return "%s %s" % (lead, reason or "Technical details say why.")


def plain(keys):
    """Plain-English names for source keys, first seen first, without repeats."""
    return list(dict.fromkeys(PLAIN.get(key, key) for key in keys))


def words(code):
    """A data code such as an agency key or topic ("sample-city-police", "na_search") read as words; "" stays ""."""
    text = " ".join(str(code or "").replace("_", " ").replace("-", " ").split())
    return text[:1].upper() + text[1:]


SIGNED_IN = " via Access"  # admin_panel.access_actor's label on a decision taken with a console sign-in


def person(actor):
    """Who did something, as G reads it (AGE-3184): an email address as it is, without the sign-in service's name
    that the journal adds (admin_panel.access_actor); a name such as "deflock-owner-agent" read as words."""
    text = str(actor or "")
    if "@" in text:
        return text[:-len(SIGNED_IN)] if text.endswith(SIGNED_IN) else text
    return words(text)


def day(value, year=True):
    """A date as G reads it: "Sep 3, 2026" (or "Sep 3"), never a zero-padded "Sep 03, 2026" (AGE-3184)."""
    return ("%s %d, %d" % (value.strftime("%b"), value.day, value.year) if year
            else "%s %d" % (value.strftime("%b"), value.day))


def pacific_day(value, year=True):
    """An ISO time as a Pacific calendar day (day()); None when it is not a time, or one without a zone."""
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return None if moment.tzinfo is None else day(moment.astimezone(ZoneInfo("America/Los_Angeles")), year)


def mail_link(message_id, words):
    """A link that opens the mail with this Message-ID in the reader's own mail program."""
    return '<a href="mid:%s">%s</a>' % (esc(urllib.parse.quote(str(message_id).strip("<>"), safe="@")), esc(words))


def sources_banner(unavailable, notes=()):
    """Top-of-page notice naming each source that could not be loaded; "" when nothing is missing."""
    text = []
    if unavailable:
        text.append("Some information could not be loaded: %s. Counts that depend on it show as unknown."
                    % ", ".join(unavailable))
    text += list(notes)
    return '<div role="status" class="diag">%s</div>' % esc(" ".join(text)) if text else ""


def more_links():
    """MORE, then the pages with menu words in the table."""
    from . import console_pages  # it imports every page, and every page imports this module

    return MORE + console_pages.nav_links()


_ICONS = {
    "Home": "M3 10l9-7 9 7v11h-6v-7H9v7H3z",
    "Agencies": "M2 8l10-5 10 5z M5 11v7 M12 11v7 M19 11v7 M3 21h18",
    "Approve": "M6 3h9l4 4v14H5V3h1 M9 13l2 2 5-5",
    "Findings": "M16 16l5 5 M18 10.5a7.5 7.5 0 1 1-15 0 7.5 7.5 0 1 1 15 0 M8 9h5 M8 12h3",
    "System": "M3 6h5m4 0h9M3 12h11m4 0h3M3 18h4m4 0h10M9 4v4m7 2v4m-7 2v4",
}


def _icon(label):
    return ('<svg aria-hidden="true" width="21" height="21" viewBox="0 0 24 24" fill="none" '
            'stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
            '<path d="%s"/></svg>' % _ICONS[label])


def _task_menu(link):
    """Group the same destinations, including pages registered by the running package."""
    remaining = {url: label for label, url in more_links() if url != "/findings"}
    remaining["/timeline"] = "Timeline"
    groups = [
        ("Requests and drafts", ("/motion", "/drafts", "/next-steps", "/timeline", "/calendar", "/asks", "/changes", "/decisions")),
        ("Research and updates", ("/documents", "/ocr-review", "/facts", "/comparison", "/findings/review",
                                  "/packets", "/public-updates", "/site-prs")),
        ("System", tuple(remaining)),
    ]
    out = []
    for title, urls in groups:
        links = "".join(link(remaining.pop(url), url, MENU_NAMES.get(url)) for url in urls if url in remaining)
        if links:
            out.append('<div role="group" aria-label="%s"><strong aria-hidden="true">%s</strong>%s</div>' %
                       (esc(title), esc(title), links))
    return "".join(out)


def overview_link(label):
    return '<a href="%s">%s</a>' % (esc(OVERVIEW), esc(label))


def nav(active=None, *, task=False):
    def link(label, href, shown=None):
        current = ' aria-current="page"' if active is not None and active in (label, shown) else ''
        icon = _icon(label) if task and (label, href) in TASK_LINKS else ""
        return '<a href="%s"%s>%s%s</a>' % (esc(href), current, icon, esc(shown or label))

    links = TASK_LINKS if task else LINKS
    more = _task_menu(link) if task else ''.join(link(*pair) for pair in more_links())
    menu = _icon("System") + "System" if task else "More"
    extra = '<details class="more"><summary>' + menu + '</summary><div class="tab-menu">' + more + '</div></details>'
    return '<nav aria-label="Sections" class="tabs">' + ''.join(link(*pair) for pair in links) + extra + '</nav>'


def start(title, active=None, *, page_style="", task=False):
    """Opening shell for renderers that accumulate a list of body fragments."""
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<meta name="robots" content="noindex,nofollow"><title>' + esc(title) +
            '</title><style>' + STYLE + '</style><style media="(max-width:699px)">' + MOBILE +
            '</style>' + ('<style>' + TASK_STYLE + '</style>' if task else '') +
            ('<style id="page-style">' + page_style + '</style>' if page_style else '') +
            '</head><body><a class="skip" href="#content">Skip to content</a>'
            '<header><p class="notice">' + esc(NOTICE) + '</p></header>' + nav(active, task=task) +
            '<main id="content" tabindex="-1">')


def run_details(contents):
    """The handler adds the pinned snapshot information after the page renders. AGE-3184 census 12-16: the box was
    "Run details and caveats" on every page; "caveats" is not an everyday word, and /runs has its own "Run details"
    page. It is named for what it holds: when the data was updated, where it came from and its limits."""
    return ('<details class="run-details"><summary>About this data</summary>'
            '<!--run-stamp-->' + contents + '</details>')


def shell(title, body_html, active=None, *, page_style=""):
    """Wrap trusted renderer HTML and static page CSS; record text must already be escaped. Every page, Home and
    Approve included, gets the same header and bottom bar, so G never sees the menu change under him."""
    return start(title, active, page_style=page_style, task=True) + body_html + END + '\n'
