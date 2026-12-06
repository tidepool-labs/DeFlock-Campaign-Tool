"""Shared, asset-free layout for the private records console."""
from .outcomes.reading import BANNER, esc

# Messages uses the existing timeline until its dedicated page lands.
LINKS = (("Home", "/"), ("Requests", "/board"), ("Approve", "/approve"), ("Messages", "/timeline"))
MORE = (("Settings", "/settings"), ("Calendar", "/calendar"), ("Library", "/documents"),
        ("Dashboard", "/dashboard"), ("Oversight", "/oversight"),
        ("Public updates", "/public-updates"), ("Packets", "/packets"), ("OCR pages", "/ocr-review"), ("Finding review", "/findings/review"), ("Automation", "/automation"), ("Jobs", "/jobs"),
        ("Drafts and next steps", "/next-steps"))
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
PLAIN = {"timeline": "the request timeline", "queue": "the approval queue", "public": "public updates",
         "packets": "update packets", "sends": "sent-mail results", "calendar": "the calendar",
         "waiting": "waiting on agencies", "received": "received documents", "links": "release links",
         "followup": "the follow-up register", "tiers": "the response reading", "proposals": "finding proposals",
         "response": "the response items", "textstate": "the document text status", "aliases": "agency name aliases"}


# One plain sentence per internal source code: what happened and what to do (S2-02).
UNAVAILABLE = {
    "missing": "This file has not been created yet; run the records step that writes it.",
    "schema_invalid": "The file is not in the expected format; ask the operator to regenerate it.",
    "not_regular_file": "The file is not a normal file, so the console will not read it.",
    "too_large": "The file is larger than the console will read.",
    "run_mismatch": "The file belongs to a different run; re-run the step for this run.",
    "shape_invalid": "The file is not in the expected format; ask the operator to regenerate it.",
    "not_loaded": "It was not loaded on this page.",
    "register_missing": "The follow-up register has not been created yet.",
    "register_invalid": "The follow-up register is not in the expected format.",
    "register_unreadable": "The follow-up register could not be read.",
    "settings_invalid": "The follow-up settings file is not valid, so reminders are off.",
    "queue_unavailable": "The approval queue could not be read.",
    "queue_invalid": "The approval queue is not in the expected format.",
    "queue_io": "The approval queue could not be read.",
    "queue_unwritable": "The records runner cannot write the approval queue folder; an operator must create it with the runner as owner.",
    "sends_unreadable": "The sent-mail results could not be read.",
    "send_results_invalid": "The sent-mail results are not valid (send_results_invalid); export again after checking the journal.",
    "send_io": "The sent-mail results could not be read (send_io); export again after checking the journal.",
    "packets_unreadable": "The update packets could not be read.",
    "console_model_missing": "The export has no copy of this data (console_model_missing); export again.",
    "console_model_invalid": "The export's copy of this data is not valid (console_model_invalid); export again.",
    "console_model_mismatch": "The export's copy of this data is from another project (console_model_mismatch).",
    "no_response_items": "The response items for this run have not been created yet.",
    "board_unreadable": "The agencies board could not be read.",
    "calendar_unreadable": "The calendar could not be read.",
    "reminders_unreadable": "Reminder status could not be read.",
}


def reason(code):
    """Plain wording for an internal source code; an unknown code gets a generic sentence that still names the code."""
    return UNAVAILABLE.get(code) or ("It could not be read; ask the operator to check the file (%s)." % code if code
                                     else "It could not be read; ask the operator to check the file.")


def unavailable_note(name, code):
    return "%s: unavailable. %s" % (name, reason(code))


def plain(keys):
    """Plain-English names for source keys, first seen first, without repeats."""
    return list(dict.fromkeys(PLAIN.get(key, key) for key in keys))


def sources_banner(unavailable, notes=()):
    """Top-of-page notice naming each source that could not be loaded; "" when nothing is missing."""
    text = []
    if unavailable:
        text.append("Some information could not be loaded: %s. Counts that depend on it show as unknown."
                    % ", ".join(unavailable))
    text += list(notes)
    return '<div role="status" class="diag">%s</div>' % esc(" ".join(text)) if text else ""


def more_links():
    """Static More links followed by the optional in-package page links."""
    # Page modules can import the shared layout while the registry is loading.
    from . import console_pages

    return MORE + console_pages.nav_links()


def nav(active=None):
    def link(label, href):
        current = ' aria-current="page"' if label == active else ''
        return '<a href="%s"%s>%s</a>' % (esc(href), current, esc(label))
    more = ''.join(link(*pair) for pair in more_links())
    extra = '<details class="more"><summary>More</summary><div class="tab-menu">' + more + '</div></details>'
    return '<nav aria-label="Sections" class="tabs">' + ''.join(link(*pair) for pair in LINKS) + extra + '</nav>'


def start(title, active=None, *, page_style=""):
    """Opening shell for renderers that accumulate a list of body fragments."""
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<meta name="robots" content="noindex,nofollow"><title>' + esc(title) +
            '</title><style>' + STYLE + '</style><style media="(max-width:699px)">' + MOBILE +
            '</style>' + ('<style id="page-style">' + page_style + '</style>' if page_style else '') +
            '</head><body><a class="skip" href="#content">Skip to content</a>'
            '<header><p class="notice">' + esc(BANNER) + '</p></header>' + nav(active) +
            '<main id="content" tabindex="-1">')


def shell(title, body_html, active=None, *, page_style=""):
    """Wrap trusted renderer HTML and static page CSS; record text must already be escaped."""
    return start(title, active, page_style=page_style) + body_html + END + '\n'
