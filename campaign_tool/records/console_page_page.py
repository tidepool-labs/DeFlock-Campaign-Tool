"""Private page viewer: one cited page's checked source text at GET /page?doc=<12 hex>&p=N (DF2307-08)."""
import re
from datetime import date
from urllib.parse import parse_qsl

from . import console_documents as cd, console_layout
from .console_page_document import FULL_HASH, PREFIX, _label, _office_names, _received

PATHS = ("/page",)
NAV = None
BANNER = "Private; source text, review required; not for publication"
PAGE = re.compile(r"[1-9][0-9]{0,8}")
SHORT = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _.:-]{0,59}")
PATH_LIKE = re.compile(
    r"(?<![\w/.<])(?:~|\.{1,2}|[A-Za-z]:|[\w~-]+)?[/\\]"
    r"(?:[\w.~-]+(?:[ ]+[\w.~-]+)*[/\\])*"
    r"(?:[\w~-]+(?:[ ]+[\w~-]+)*\.[\w~-]+|[\w.~-]+)[/\\]?"
)
OMITTED = "[omitted]"
ROUTES = {"native": "Native", "ocr": "OCR"}
BANDS = {"below_80": "Below 80", "at_least_80": "80 or above", "not_recorded": "Not recorded", "not_applicable": "Not applicable"}
REVIEWS = {"pending": "Awaiting review", "confirmed": "Confirmed", "rejected": "Rejected; not ready",
           "model_corrected": "Model-corrected (G-authorized 12-10); this is the corrected text the analysis reads, the OCR "
                              "text is kept unchanged on the OCR review page",
           "not_applicable": "Not applicable"}
REASONS = {"page_bytes": "the page is larger than the export's per-page limit",
           "page_count": "the export reached its page-count limit",
           "total_bytes": "the export reached its total size limit"}
KINDS = {"fact": "Fact statement", "gap": "Gap proposal", "deadline": "Deadline"}


def _clean(text):
    """Source text with full digests and file paths replaced by a marker (before escaping); everything else is kept."""
    return PATH_LIKE.sub(OMITTED, FULL_HASH.sub(OMITTED, text))


def _query(path):
    try:
        found = parse_qsl(path.partition("?")[2], keep_blank_values=True, strict_parsing=True, max_num_fields=2)
        values = dict(found)
        if len(found) != 2 or set(values) != {"doc", "p"} or not PREFIX.fullmatch(values["doc"]) or not PAGE.fullmatch(values["p"]):
            raise ValueError
        return values["doc"], int(values["p"])
    except ValueError:
        return None


# ---- plain words for G (AGE-3184) ---------------------------------------------------------------------------
PURPOSE = "The text of one page our notes quote, so you can check the quote against it. Nothing here is public."
STATE_HEAD = {"not_applicable": "Its text came straight from the file", "pending": "Its scanned text is not checked yet",
              "confirmed": "Its scanned text was checked", "rejected": "Its scanned text was rejected, so do not rely on it",
              "model_corrected": "The model corrected its scanned text. This is the text the analysis reads."}
QUALITY = {"below_80": "hard to read", "at_least_80": "easy to read", "not_recorded": "reading quality not known"}
MISSING = {"page_bytes": "The page is too large to copy to this console.",
           "page_count": "Too many pages were quoted to copy them all to this console.",
           "total_bytes": "The quoted pages together are too large to copy to this console."}
QUOTE_KINDS = {"fact": "A fact", "gap": "A possible gap", "deadline": "A deadline"}
STYLE = """
.facts{padding-left:1.1rem}.facts li{margin:.4rem 0}main>pre{background:var(--card);border:1px solid var(--line);
    border-radius:.5rem;padding:.75rem}.tech{font-size:.9rem;color:var(--muted)}
"""


def _quote_label(label):
    try:
        day = date.fromisoformat(label)
        return "%s %d, %d" % (day.strftime("%b"), day.day, day.year)
    except (TypeError, ValueError):
        return console_layout.words(label)


def _plain(prefix, page, row, omitted, names=None, model=None):
    esc = console_layout.esc
    office = cd._name(None if row is None or _label(row["agency"]) == "Unknown" else cd._key(model or {}, row["agency"]),
                      names)
    out = ["<h1>Page %d of a document from %s</h1>" % (page, esc(office)) if row is not None else
           "<h1>Page %d of a document</h1>" % page,
           '<p class="purpose">%s</p><p><a href="/document?id=%s">Back to this document</a> '
           '<a href="/documents">Back to documents</a></p>' % (esc(PURPOSE), prefix)]
    if row is None:
        out.append('<section class="task"><h2>This page\'s text is not shown here</h2><p>%s</p></section>'
                   % esc(MISSING[omitted]))
        return out
    pending = row["route"] == "ocr" and row["review_state"] == "pending"
    day = cd._day(row["received_at"])
    facts = ["Received " + day if day else "Date received not known"]
    if row["route"] == "ocr" and row["confidence_band"] in QUALITY:
        facts.append(QUALITY[row["confidence_band"]])
    out.append('<section class="task"><h2>%s</h2><p>%s.</p>%s</section>' % (
        esc(STATE_HEAD[row["review_state"]] if row["route"] == "ocr" or row["review_state"] != "not_applicable"
            else STATE_HEAD["not_applicable"]), esc(" · ".join(facts)),
        '<a class="task-primary" href="/ocr-review">Check scanned pages</a>' if pending else ""))
    out.append('<h2>Page text</h2><pre>%s</pre>' % esc(_clean(row["text"])))
    if row["citations"]:
        out.append('<h2>What quotes it</h2><ul class="facts">%s</ul>' % "".join(
            "<li>%s: %s</li>" % (QUOTE_KINDS[c["kind"]], esc(_quote_label(_label(c["label"], SHORT))))
            for c in row["citations"]))
    return out


def _render(prefix, page, row, omitted, names=None, model=None):
    """names: the offices' own names (console_page_document._office_names); None or {} keeps the key as words.
    model: the loaded documents model, so an alias resolves to its office key first, as on the Documents list."""
    esc = console_layout.esc
    # Technical details: the page as it read before AGE-3184, unchanged apart from the heading levels.
    tech = [f"<p>{BANNER}</p>", f"<p>Document {prefix}, page {page}</p>"]
    if row is None:
        tech.append(f"<p>This page's text is not in the console export: {REASONS[omitted]}.</p>")
    else:
        meta = (("Agency", _label(row["agency"])), ("Received (Pacific)", _received(row["received_at"])),
                ("Text route", ROUTES[row["route"]]), ("OCR confidence", BANDS[row["confidence_band"]]),
                ("Review state", REVIEWS[row["review_state"]]))
        tech.append("<dl>" + "".join(f"<dt>{name}</dt><dd>{esc(value)}</dd>" for name, value in meta) + "</dl>")
        tech.append("<h3>Cited by</h3><ul>" + "".join(
            "<li>%s: %s</li>" % (KINDS[c["kind"]], esc(_label(c["label"], SHORT))) for c in row["citations"]) + "</ul>")
    body = _plain(prefix, page, row, omitted, names, model)
    body.append('<details class="tech"><summary>Technical details</summary>%s</details>' % "\n".join(tech))
    return (console_layout.start("Cited page", "Documents", page_style=STYLE, task=True) + "\n".join(body) + "\n" +
            console_layout.run_details("") + console_layout.END + "\n")


def serve(handler):
    query = _query(handler.path)
    if query is None:
        handler._fail(400, "That page link is not complete", "Open the page again from its document. Nothing was saved or decided.")
        return True
    prefix, page = query
    options = handler.options
    try:
        model = options["source"].cited_pages(options["run_id"])
        received = cd.load(options["project"], options["run_id"], pages=False)
    except (ValueError, OSError, KeyError, AttributeError):
        model = received = None
    if not model or model.get("state") != "ok" or received is None or "items" not in (received["received"].get("doc") or {}):
        handler._fail(503, "The quoted pages are not available right now")
        return True
    digests = {r["original_sha256"] for r in model["pages"] + model["not_exported"]}
    digests |= {i["original_sha256"] for i in cd._items(received) if isinstance(i.get("original_sha256"), str)}
    matches = {d for d in digests if d.startswith(prefix)}
    if len(matches) > 1:
        handler._fail(409, "That link matches more than one document", "Open the page again from its document. Nothing was saved or decided.")
        return True
    digest = next(iter(matches), None)
    row = next((r for r in model["pages"] if r["original_sha256"] == digest and r["page"] == page), None)
    skipped = next((r for r in model["not_exported"] if r["original_sha256"] == digest and r["page"] == page), None)
    if row is None and skipped is None:
        handler._fail(404, "That page is not one of the quoted pages")
    else:
        handler._send(200, _render(prefix, page, row, skipped and skipped["reason"], _office_names(options), received))
    return True
