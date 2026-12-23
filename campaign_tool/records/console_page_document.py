"""Private, metadata-only document drill-down over the request's pinned inputs."""
import re
import sqlite3
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl
from zoneinfo import ZoneInfo

from . import console_documents as cd, console_layout, console_ocr, finding_review, ocr_review
from .extraction_routes import OCR_METHOD, VISION_METHOD
from .outcomes import received_items as ri
from .outcomes.reading import esc
from .run_stages import LedgerBusy, snapshot_ro

PATHS = ("/document",)
NAV = None
PREFIX = re.compile(r"[0-9a-f]{12}")
PACIFIC = ZoneInfo("America/Los_Angeles")
IDENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_:-]{0,127}")
TOPIC = re.compile(r"[A-Za-z0-9][A-Za-z0-9 &'(),_-]{0,119}")
REASON = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ,;:()_-]{0,199}")
FULL_HASH = re.compile(r"[0-9a-f]{64}", re.I)
OCR_METHODS = (OCR_METHOD, VISION_METHOD, "ocrmypdf", "tesseract")
OCR_REVIEW = {"pending": "Awaiting review", "confirmed": "Confirmed", "rejected": "Rejected; not ready",
              "corrected": "Model-corrected (G-authorized 12-10)"}  # AGE-2758: console_ocr's state of a corrected page
FINDING_STATES = {"unreviewed": "Unreviewed", "approved": "Approved", "rejected": "Rejected", "deferred": "Deferred"}
TEXT_ROUTES = {"awaiting_ocr": "Awaiting OCR", "waiting": "Awaiting extraction", "could_not_be_read": "Read error",
               "ocr_unreviewed": "OCR — awaiting visual review", "ocr_flagged": "OCR — usable with a review flag",
               cd.OWN_TEXT: "Own text — awaiting visual review"}


def _label(value, pattern=IDENT):
    # Admit only display identifiers/titles, not arbitrary paths, URLs, filenames or embedded digests.
    return value if isinstance(value, str) and pattern.fullmatch(value) and not FULL_HASH.search(value) else "Unknown"


def _received(value):
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is not None:
            return stamp.astimezone(PACIFIC).strftime("%Y-%m-%d %H:%M %Z")
    except (TypeError, ValueError, OverflowError):
        pass
    return "Unknown"


# What the ledger says of one document: its pages, its file, its steps.
PAGES = ("SELECT page_no, method, status, reason, needs_visual_review, confidence, derivative_sha256 "
         "FROM page_state WHERE original_sha256=? ORDER BY page_no")
FILE = "SELECT mime_detected, bytes, first_seen_at FROM originals WHERE sha256=?"
STEPS = "SELECT stage, status, reason FROM stage_state WHERE original_sha256=? ORDER BY rowid"


def _ledger(project, digest, rows):
    """Use only metadata, never the current extraction's evidence files. None: these rows could not be read."""
    path = Path(project) / "processing-v1" / "ledger.sqlite"
    try:
        if not path.is_symlink() and not path.parent.is_symlink():
            with snapshot_ro(path) as db:
                return db.execute(rows, (digest,)).fetchall()
    except (OSError, sqlite3.Error, LedgerBusy):
        pass
    return None  # RETURN #2297: an unreadable page list is not an empty one


def _ocr_text(method, status, reason):
    return method in OCR_METHODS and status == "partial" and reason != "ocr_skipped_machine_text"


TRUNCATED = "Only part of the OCR review queue is in this export."
UNREADABLE = "The OCR review queue could not be read."


def _live_ocr_rows(project, digest, pages):
    # LiveSource.ocr_pages() reads page text to build the review screen; this route must not call it.
    rows = [{"original_sha256": digest, "page_no": page, "confidence": confidence, "derivative_sha256": derivative}
            for page, method, status, reason, flagged, confidence, derivative in pages
            if _ocr_text(method, status, reason) and flagged == 1]
    if rows:
        reviews = Path(project) / "ocr-review-v1" / "reviews.jsonl"
        done = {ocr_review.binding(r): r["decision"]
                for r in ocr_review.read_reviews(reviews) if r["original_sha256"] == digest}
        fixed = {ocr_review.binding(r) for r in ocr_review.read_corrections(reviews)}  # AGE-2758, as console_ocr
        for row in rows:
            row["state"] = done.get(ocr_review.binding(row), "corrected" if ocr_review.binding(row) in fixed else "pending")
    return {"rows": rows, "truncated": False}


def _ocr(options, digest, pages, state):
    """(flagged rows, note): rows None when the review data is not known; note TRUNCATED or UNREADABLE (technical)."""
    source = options["source"]
    scanned = state in ("ocr_unreviewed", "ocr_flagged")
    try:
        if source.snapshot:
            # Use the frozen review projection, including its truncation; do not fill gaps from live data.
            doc = source.ocr_pages()
        elif pages:
            doc = _live_ocr_rows(options["project"], digest, pages)
        else:
            return None, UNREADABLE if scanned or pages is None else ""
    except (console_ocr.OcrPagesError, OSError, ValueError, TypeError, KeyError):
        return None, UNREADABLE  # RETURN #2297: an unreadable review source is not an empty one
    methods = {row[0]: row[1:4] for row in pages or ()}
    flagged = {}
    for row in doc["rows"]:
        if not isinstance(row, dict) or row.get("original_sha256") != digest:
            continue
        n, confidence, review = row.get("page_no"), row.get("confidence"), row.get("state")
        if (type(n) is not int or not 1 <= n <= 100000 or not isinstance(review, str) or review not in OCR_REVIEW
                or "confidence" not in row or confidence is not None
                and (type(confidence) not in (int, float) or not 0 <= confidence <= 100)):
            continue
        if n in methods and not _ocr_text(*methods[n]):
            continue  # page_state also flags native and failed pages
        if n not in methods and confidence is None and not scanned:
            continue  # without a known method or confidence, the model alone is not OCR evidence
        band = "Not recorded" if confidence is None else ("Below 80" if ocr_review.bucket(confidence) == "hold" else "80 or above")
        flagged[n] = (n, band, OCR_REVIEW[review])
    if scanned and not pages and not flagged:
        return None, UNREADABLE  # RETURN #2297: without its page list a scanned document may still have pages to check
    note = TRUNCATED if doc["truncated"] else ""
    return [flagged[n] for n in sorted(flagged)], note


def _asks(model, items):
    tiers = model["tiers"].get("doc")
    if tiers is None:
        return None
    bindings = {}
    for item in items:
        if item.get("agency_id") and item.get("request_id") and item.get("item_id"):
            key = (cd._key(model, item["agency_id"]), item["request_id"])
            bindings.setdefault(key, set()).add(item["item_id"])
    rows = set()
    for req in tiers["requests"]:
        ids = bindings.get((cd._key(model, req.get("agency_key")), req.get("request_id")))
        if ids:
            rows.update((_label(req.get("request_id")), _label(ask["ask_id"]), ask["state"]) for ask in req["asks"]
                        if any(isinstance(ev, dict) and ev.get("item_id") in ids for ev in ask.get("evidence") or []))
    return sorted(rows)


def _expiries(model, digest, items):
    register = model["links"].get("doc")
    if register is None:
        return None
    ids = {i["item_id"] for i in items if i.get("item_id")}

    def cites(source):
        original = source.get("original_sha256")
        item = source.get("item_id")
        return original == digest or (original is None and isinstance(item, str) and item in ids)

    rows = set()
    for link in register.get("links", []):
        sources = link.get("sources", [])
        if not any(map(cites, sources)):
            continue
        expiry = link.get("expiry") or {}
        # A shared link's merged date belongs to the source cited in expiry, not to every notice.
        if not (cites(expiry) or (expiry.get("original_sha256") is None and expiry.get("item_id") is None
                                 and all(map(cites, sources)))):
            continue
        try:
            day = date.fromisoformat(expiry.get("date", "") or "").isoformat()
        except (TypeError, ValueError):
            continue
        status, _ = cd._status({"expiry": {"date": day}}, datetime.now(timezone.utc))
        rows.add((day, status.replace("_", " ").capitalize()))
    return sorted(rows)


def _findings(root, digest, items):
    try:
        agencies = sorted({i["agency_id"] for i in items if _label(i.get("agency_id")) != "Unknown"})
        return [(_label(agency), _label(row.get("topic"), TOPIC), FINDING_STATES.get(row["review_state"], "Unknown"))
                for agency in agencies for row in finding_review.list_findings(root, agency=agency)
                if row.get("agency") == agency and any(f.get("source_sha256") == digest for f in row.get("facts", []))]
    except (finding_review.FindingReviewError, OSError, ValueError, KeyError, TypeError):
        return None


def _section(title, columns, rows, empty):
    return (f"<h2>{title}</h2>" + (cd._table(columns, rows, title) if rows else
                                    f"<p>{title} unavailable.</p>" if rows is None else f"<p>{empty}</p>"))


# ---- plain words for G (AGE-3184) ---------------------------------------------------------------------------
PURPOSE = "What this document is, whether its text can be used, and what it answers. Nothing here is public."
TEXT_HEAD = {"text_reviewed": "Its text is ready to use", "Native": "Its text is ready to use",
             "ocr_flagged": "Its scanned text can be used, with a note to check it",
             "ocr_unreviewed": "Its scanned text is not checked yet", "OCR": "Its text was read from a scan",
             cd.OWN_TEXT: "Its text is not checked yet",
             "awaiting_ocr": "It is waiting to be read", "waiting": "It is waiting to be read",
             "could_not_be_read": "It could not be read"}
PAGE_REVIEW = {"Awaiting review": "not checked yet", "Confirmed": "checked", "Rejected; not ready": "rejected, not used",
               "Model-corrected (G-authorized 12-10)": "corrected by the model"}
QUALITY = {"Below 80": "hard to read", "80 or above": "easy to read", "Not recorded": "reading quality not known"}
KIND_WORDS = {"response": "A reply", "extension": "A request for more time", "denial": "A refusal",
              "fee": "A fee notice", "records": "Records", "other": "A document"}
FINDING_WORDS = {"Unreviewed": "not reviewed yet", "Approved": "approved", "Rejected": "rejected",
                 "Deferred": "put off for later"}
LINK_WORDS = {"Expired": "The download link expired on %s.", "Expiring soon": "The download link stops working on %s.",
              "Active": "The download link works until %s."}
STYLE = """
.facts{padding-left:1.1rem}.facts li{margin:.4rem 0}.tech{font-size:.9rem;color:var(--muted)}
"""


def _when(iso_day):
    day = date.fromisoformat(iso_day)
    return "%s %d, %d" % (day.strftime("%b"), day.day, day.year)


def _plain_answers(asks):
    if asks is None:
        return "<p>Which of our questions it answers could not be read.</p>"
    if not asks:
        return "<p>It does not answer any of our questions that we know of.</p>"
    by_request = {}
    for request, _ask, state in asks:
        by_request.setdefault(request, []).append(cd.ASK_WORDS.get(state, "not read yet"))
    lines = []
    # A request is never named by its code here (AGE-3184); the codes stay in Technical details.
    for i, (_request, states) in enumerate(sorted(by_request.items())):
        counts = ", ".join("%d %s" % (n, word) for word, n in sorted(Counter(states).items(), key=lambda kv: -kv[1]))
        which = "" if len(by_request) == 1 else " for one request" if i == 0 else " for another request"
        lines.append("<li>%s%s: %s.</li>" % (esc(cd._count(len(states), "question")), which, esc(counts)))
    return '<ul class="facts">%s</ul>' % "".join(lines)


def _office_names(options):
    """{agency key: name} from this run's fact sheets, so the heading names the office the way the Documents list
    does ("Arroyo Grande Police Department", not the key read as words, "Arroyogrande"; AGE-3184 census 12-16).
    {} when the sheets cannot be read: the heading keeps the key as words."""
    from .console_page_facts import agency_names  # imported here: console_page_facts reaches console_export
    try:
        return agency_names(options["project"], options["run_id"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def _plain(items, metadata, pages, state, route, ocr, note, asks, expiries, findings, analysis_on, names=None,
           model=None):
    """What G reads first: what the document is, whether its text can be used, the one thing to do, what it answers.
    model: the loaded documents model, so an alias resolves to its office key before the name lookup, as on the
    Documents list (RETURN #2514)."""
    agency, _request, _received_at, kind = next(iter(metadata), ("Unknown",) * 4)
    office = cd._name(None if agency == "Unknown" else cd._key(model or {}, agency), names)
    title = "%s from %s" % (KIND_WORDS.get(kind, "A document"), office)
    waiting = [row for row in ocr or () if row[2] == "Awaiting review"]
    head = ("%s to check" % cd._count(len(waiting), "scanned page") if waiting else
            TEXT_HEAD.get(state or "") or TEXT_HEAD.get(route) or "Whether its text can be used is not known")
    # RETURN #2297: a cut-short or unreadable review list is not an empty one. For a scanned document G is told so and
    # keeps the button, since pages left out of the list may still wait for him.
    gap = ("Only some scanned pages are listed here, so there may be more to check." if note == TRUNCATED else
           "We could not read which scanned pages still need checking." if ocr is None and note == UNREADABLE else "")
    scanned = state in ("ocr_unreviewed", "ocr_flagged") or route == "OCR"
    own = state == cd.OWN_TEXT  # some of its pages wait, and the list above has scanned pages only
    check = own or bool(waiting) or bool(gap) and scanned
    day = next((d for d in (cd._day(i.get("received_at")) for i in items if i.get("received_at")) if d), None)
    facts = ["Received " + day if day else "Date received not known"]
    # AGE-3184 census 12-17: "Received Oct 27, 2026 · number of pages not known." An unknown page count gives G
    # nothing to do or check, so it is left out; a known count is still said.
    if pages:
        facts.append(cd._count(len(pages), "page"))
    out = ["<h1>%s</h1>" % esc(title),
           '<p class="purpose">%s <a href="/documents">Back to documents</a></p>' % esc(PURPOSE),
           '<section class="task"><h2>%s</h2><p>%s.</p>%s%s</section>' % (
               esc(head), esc(" · ".join(facts)), "<p>%s</p>" % esc(gap) if gap and (scanned or waiting) else "",
               '<a class="task-primary" href="/ocr-review">Check %spages</a>' % ("" if own else "scanned ") if check else "")]
    if len(metadata) > 1:
        out.append("<p>It came in %s.</p>" % esc(cd._count(len(metadata), "time")))
    if ocr:
        out.append('<details class="pages"><summary>Scanned pages (%d)</summary><ul class="facts">%s</ul></details>' % (
            len(ocr), "".join("<li>Page %d · %s · %s</li>" % (n, esc(QUALITY[band]), esc(PAGE_REVIEW[review]))
                              for n, band, review in ocr)))
    out.append("<h2>What it answers</h2>" + _plain_answers(asks))
    if expiries is None:
        out.append("<p>Its download link could not be read.</p>")
    for day_iso, status in expiries or ():
        out.append("<p>%s</p>" % esc(LINK_WORDS.get(status, "The download link has an end date of %s.") % _when(day_iso)))
    if analysis_on:
        out.append("<h2>Findings that cite it</h2>")
        if findings is None:
            out.append("<p>Findings could not be read.</p>")
        elif not findings:
            out.append("<p>No findings cite it.</p>")
        else:
            out.append('<ul class="facts">%s</ul>' % "".join(
                "<li>%s · %s</li>" % (esc(topic), esc(FINDING_WORDS.get(review, "review state not known")))
                for _agency, topic, review in findings))
    return out


def _render(options, model, digest, items, analysis):
    pages, file, steps = (_ledger(options["project"], digest, rows) for rows in (PAGES, FILE, STEPS))
    state = next((cd.text_state(r) for r in (model["textstate"].get("doc") or {}).get("records", [])
                  if r.get("sha256") == digest), None)
    ocr, note = _ocr(options, digest, pages, state)
    route = TEXT_ROUTES.get(state or "")
    if route is None:
        if ocr or any(_ocr_text(method, status, reason) for _, method, status, reason, *_ in pages or ()):
            route = "OCR"
        elif state == "text_reviewed" and pages and all(method in ocr_review.NATIVE_METHODS and status == "ok"
                                                       for _, method, status, *_ in pages):
            route = "Native"
        else:
            route = "Unknown"
    metadata = dict.fromkeys((_label(i.get("agency_id")), _label(i.get("request_id")), _received(i.get("received_at")),
                              i["kind"] if i.get("kind") in ri.KINDS else "Unknown") for i in items)
    asks, expiries = _asks(model, items), _expiries(model, digest, items)
    findings = _findings(analysis, digest, items) if analysis is not None else None
    # Technical details: the page as it read before AGE-3184, unchanged apart from the heading level.
    tech = [f"<p>Document {digest[:12]}</p><p>{cd.LABEL}</p>"]
    for fields in metadata:
        tech.append("<dl>" + "".join(f"<dt>{name}</dt><dd>{console_layout.esc(value)}</dd>"
                                     for name, value in zip(("Agency", "Request", "Received (Pacific)", "Kind"), fields)) + "</dl>")
    tech.append(f'<dl><dt>Pages</dt><dd>{len(pages or ()) or "Unknown"}</dd><dt>Text route</dt><dd>{route}</dd></dl>')
    kind, size, saved = (file or [(None, None, None)])[0]
    tech.append(f'<dl><dt>File type</dt><dd>{esc(kind or "Unknown")}</dd><dt>Size</dt>'
                f'<dd>{"Unknown" if size is None else f"{size:,} bytes"}</dd>'
                f'<dt>First saved (Pacific)</dt><dd>{_received(saved)}</dd></dl>')
    tech.append(_section("Steps", ("Step", "State", "Reason"), steps and [
        (step, state, "" if state == "done" else _label(reason or "not recorded", REASON)) for step, state, reason in steps],
        "No steps recorded."))
    tech.append(_section("Flagged OCR pages", ("Page", "OCR confidence", "Review"), ocr, "No flagged OCR pages shown."))
    if note:
        tech.append(f"<p>{note}</p>")
    tech.append('<p><a href="/ocr-review">Open OCR review</a></p>')
    tech.append(_section("Linked asked items", ("Request", "Asked item", "Disposition"), asks, "No asked items matched."))
    tech.append(_section("Release-link expiry", ("Expiry", "Status"), expiries, "No attributable expiry recorded."))
    if analysis is not None:
        tech.append(_section("Citing findings", ("Agency", "Topic", "Review state"), findings, "No findings cite this document."))
    body = _plain(items, metadata, pages, state, route, ocr, note, asks, expiries, findings, analysis is not None,
                  _office_names(options), model)
    body.append('<details class="tech"><summary>Technical details</summary>%s</details>' % "\n".join(tech))
    return (console_layout.start("Document details", "Documents", page_style=STYLE, task=True) + "\n".join(body) +
            "\n" + console_layout.run_details("") + console_layout.END + "\n")


def serve(handler):
    try:
        [(key, prefix)] = parse_qsl(handler.path.partition("?")[2], keep_blank_values=True,
                                    strict_parsing=True, max_num_fields=1)
        if key != "id" or not PREFIX.fullmatch(prefix):
            raise ValueError
    except ValueError:
        handler._fail(400, "That document link is not complete", "Open the document again from its list. Nothing was saved or decided.")
        return True
    options = handler.options
    try:
        model = cd.load(options["project"], options["run_id"], pages=False)
    except ValueError:
        model = None
    if model is None or "items" not in (model["received"].get("doc") or {}):
        handler._fail(503, "The documents are not available right now")
        return True
    matches = {}
    for item in cd._items(model):
        digest = item.get("original_sha256")
        if isinstance(digest, str) and ri.is_hash(digest) and digest.startswith(prefix):
            matches.setdefault(digest, []).append(item)
    if not matches:
        handler._fail(404, "Document not found")
    elif len(matches) > 1:
        handler._fail(409, "That link matches more than one document", "Open the document again from its list. Nothing was saved or decided.")
    else:
        (digest, items), = matches.items()
        handler._send(200, _render(options, model, digest, items, handler.server.analysis_root))
    return True
