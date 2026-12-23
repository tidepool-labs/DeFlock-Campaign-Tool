"""Admin console page to confirm or reject one OCR page (OCR-REVIEW-ROUTE-1).

``records console-export`` writes ``console-model/ocr-pages.json`` inside the container: every page the OCR stage flagged
for a person (``page_state.needs_visual_review``), its confidence, whether a person has already decided it and, for a page
still waiting, the current extraction text. The console serves ``GET /ocr-review`` (the list) and ``GET /ocr-review?id=``
(one page with its text) from that pinned export. ``POST /ocr-review/confirm`` and ``/ocr-review/reject`` decide ONE page
and are journaled like the console's other decisions (``console_journal``); the next ``records decisions-apply`` hands the
entry to the existing ``ocr_review.mark``. Nothing is written to the export or the live project here, nothing is signed,
sent or published, and a confirmed page only becomes readable text for the findings lane, which still needs its own review.

Review-required: the page shows OCR text, not the page image, so the person compares it with the original document.
"""
import hashlib
import hmac
import json
import math
import os
import re
import sqlite3
import stat
import urllib.parse
from pathlib import Path

from . import approval_queue as aq, console_layout, ocr_review, run_stages
from .outcomes import received_items as ri
from .outcomes.reading import esc

SCHEMA = "records-console-ocr-pages-v1"
PAGE_ID = re.compile(r"[0-9a-f]{64}-[1-9][0-9]{0,5}")
SHA = re.compile(r"[0-9a-f]{64}")
ROUTES = {"/ocr-review/confirm": "ocr_confirm", "/ocr-review/reject": "ocr_reject"}
FIELDS = {"ocr_confirm": {"csrf_token", "id", "derivative_sha256", "confidence", "read"},
          "ocr_reject": {"csrf_token", "id", "derivative_sha256", "confidence"}}
LABEL = "console-reviewer"  # the label the page writes to reviews.jsonl (a role, never a name; the journal holds the actor)
MAX_ROWS = 1000
MAX_PAGE_TEXT = 20000
MAX_TOTAL_TEXT = 32 * 1024 * 1024
CITE_CAP = 64 * 1024 * 1024  # the producers' own output cap, per citation source file
REFUSED = "Not saved: this copy of the console cannot save choices about scanned pages"
LATER = "A later records update may use it or turn it down."  # never a promise that it applies (AGE-3184 #2375)
NOTE = "Your choice is saved here. %s Nothing is sent or published." % LATER
SHOWN = 10  # pages listed open on /ocr-review; the rest sit in one folded list (AGE-3184: one job, short page)
BUCKET_WORDS = {"spot_check": "OCR confidence 80 or more: spot check", "hold": "held until a person confirms"}


class OcrPagesError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def page_id(sha, page):
    return "%s-%d" % (sha, page)


def _unavailable(code):
    return {"state": "unavailable", "code": code}


def _page_text(db, processing, digest, wanted):
    """-> ({page: text}, None) or ({}, code). The current extraction's text per page; never a partial answer."""
    try:
        units, diagnostics, _ = ri._current_units(db, processing, digest)
    except (ValueError, OSError):
        return {}, "extraction_unavailable"
    if diagnostics or not units:
        return {}, "extraction_unavailable"
    found = {}
    for unit in sorted(units, key=lambda u: (u["page"], u["ordinal"])):
        if unit["page"] in wanted:
            found.setdefault(unit["page"], []).append(unit["text"])
    return {page: "\n".join(texts) for page, texts in found.items()}, None


def _collect(db, processing, reviews):
    db.row_factory = sqlite3.Row
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='page_state'").fetchone():
        return {"rows": [], "counts": dict(pending=0, confirmed=0, rejected=0), "truncated": False}
    flagged = ocr_review.pages(db)
    decisions = {ocr_review.binding(r): r["decision"] for r in ocr_review.read_reviews(reviews)} if flagged else {}
    corrections = {ocr_review.binding(r): r for r in ocr_review.read_corrections(reviews)} if flagged else {}
    counts, rows, truncated, total = dict(pending=0, confirmed=0, rejected=0), [], False, 0
    waiting = 0  # waiting rows listed so far: the cap counts these only, never the pages already decided
    texts = {}
    for page in flagged:
        decision = decisions.get(ocr_review.binding(page))
        correction = None if decision else corrections.get(ocr_review.binding(page))
        state = {"confirmed": "confirmed", "rejected": "rejected"}.get(decision, "corrected" if correction else "pending")
        counts["confirmed" if state == "corrected" else state] += 1  # a verified correction makes the page usable
        row = {"id": page_id(page["original_sha256"], page["page_no"]), "original_sha256": page["original_sha256"],
               "page_no": page["page_no"], "confidence": page["confidence"], "derivative_sha256": page["derivative_sha256"],
               "bucket": ocr_review.bucket(page["confidence"]), "state": state, "text": None, "text_code": None,
               "text_truncated": False}
        if correction:  # AGE-2758: the corrected text next to the original OCR text, which is kept as it was
            row.update(corrected_text=correction["corrected_text"][:MAX_PAGE_TEXT],
                       corrector_model=correction["corrector_model"], verifier_model=correction["verifier_model"])
        if state in ("pending", "corrected"):
            if state == "pending" and (waiting >= MAX_ROWS or total >= MAX_TOTAL_TEXT):
                truncated = True
                continue
            waiting += state == "pending"
            if page["original_sha256"] not in texts:
                wanted = {p["page_no"] for p in flagged if p["original_sha256"] == page["original_sha256"]}
                texts[page["original_sha256"]] = _page_text(db, processing, page["original_sha256"], wanted)
            by_page, code = texts[page["original_sha256"]]
            text = by_page.get(page["page_no"])
            if text is None:
                row["text_code"] = code or "page_text_missing"
            else:
                row["text_truncated"] = len(text) > MAX_PAGE_TEXT
                row["text"] = text[:MAX_PAGE_TEXT]
                total += len(row["text"].encode("utf-8"))
        rows.append(row)
    return {"rows": rows, "counts": counts, "truncated": truncated}


def model(project):
    """The console-model body for the live project (read-only), or {"state": "unavailable", "code": ...}."""
    project = Path(os.path.abspath(project))
    processing = project / "processing-v1"
    try:
        with run_stages.ledger_ro(processing) as db:
            body = _collect(db, processing, project / "ocr-review-v1" / "reviews.jsonl")
    except run_stages.LedgerBusy:
        return _unavailable("ledger_busy")
    except ocr_review.ChainBroken:
        return _unavailable("ocr_review_chain_broken")
    except (sqlite3.Error, OSError, ValueError, KeyError, TypeError):
        return _unavailable("model_unreadable")
    return body


def _items(project, run_id):
    """{original sha256: received item} from this run's received-items.json; {} when it cannot be read."""
    from . import console_documents as cd
    try:
        got = cd._read(Path(os.path.abspath(project)) / "run-outputs" / run_id / "outcomes" / "received-items.json", ri.SCHEMA)
    except (ValueError, OSError):
        return {}
    items = (got.get("doc") or {}).get("items", []) if got["state"] == "ok" else []
    found = {}
    for item in items:
        if type(item) is dict and isinstance(item.get("original_sha256"), str):
            found.setdefault(item["original_sha256"], item)
    return found


def _read_json(dir_fd, name, schema, run_id):
    """-> (document, raw bytes) of one same-run file below the pinned dir_fd: no symlink, never blocking, 64 MiB cap, strict JSON."""
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("not_regular")
        raw = aq._read_capped(fd, CITE_CAP)
    finally:
        os.close(fd)
    doc = aq._strict_load(raw, "citation_source") if len(raw) <= CITE_CAP else None
    if type(doc) is not dict or doc.get("schema") != schema or doc.get("run_id") != run_id:
        raise ValueError("citation_source_invalid")
    return doc, raw


def _list(value):
    if type(value) is not list or not all(type(v) is dict for v in value):
        raise ValueError("citation_container")
    return value


def _page(value):
    if type(value) is not int or value < 1:
        raise ValueError("citation_page")
    return value


def _count_citations(sheets, gaps, load_items):
    """{(original sha256, page): statements + unique document proposals citing it}. Raises ValueError on any doubt."""
    counts = {}

    def add(sha, page):
        if type(sha) is not str or not SHA.fullmatch(sha):
            raise ValueError("citation_hash")
        key = (sha, _page(page))
        counts[key] = counts.get(key, 0) + 1

    for agency in _list(sheets.get("agencies")):
        fields = agency.get("fields")
        if type(fields) is not dict:
            raise ValueError("citation_container")
        for field in fields.values():
            if type(field) is not dict:
                raise ValueError("citation_container")
            for statement in _list(field.get("statements")):
                citation = statement.get("citation")
                if type(citation) is not dict:
                    raise ValueError("citation_container")
                add(citation.get("document_sha256"), citation.get("page"))
    seen, documents = set(), []
    for agency in _list(gaps.get("agencies")):
        for request in _list(agency.get("requests")):
            for proposal in _list(request.get("proposals")):  # review_list only repeats these ids; it is never counted
                ident = proposal.get("proposal_id")
                if type(ident) is not str or not ident:
                    raise ValueError("citation_proposal_id")
                if ident in seen:
                    continue
                seen.add(ident)
                if proposal.get("evidence_kind") == "document":  # a ledger-only proposal has no page to cite
                    documents.append((proposal.get("item_id"), _page(proposal.get("page"))))
                elif proposal.get("evidence_kind") != "ledger_field":
                    raise ValueError("citation_evidence_kind")
    if documents:
        by_item, received_sha = load_items()
        if gaps.get("received_items_sha256") != received_sha:  # the proposals were made from exactly these received items
            raise ValueError("citation_binding")
        for item_id, page in documents:
            shas = by_item.get(item_id) if type(item_id) is str else None
            if shas is None or len(shas) != 1:
                raise ValueError("citation_item")
            add(next(iter(shas)), page)
    return counts


def _citations(project, run_id):
    """{(sha256, page): cited-by count} from this run's fact sheets and gap proposals, or None (unknown) when any
    required input cannot be read and checked. Read-only; nothing partial is kept."""
    from . import console_export as ce
    fds = []
    try:
        if not ce.RUN_ID.fullmatch(run_id) or run_id in (".", ".."):
            raise ValueError("citation_run_id")
        fds.append(os.open(os.path.abspath(project), os.O_RDONLY | os.O_DIRECTORY))
        for parts in (["run-outputs", run_id], ["run-outputs", run_id, "outcomes"]):
            fd = ce._open_chain(fds[0], parts)
            if fd is None:
                raise ValueError("citation_missing")
            fds.append(fd)
        run_dir, outcomes = fds[1], fds[2]
        sheets, _ = _read_json(run_dir, "agency-factsheets.json", "records-agency-factsheets-v1", run_id)
        gaps, _ = _read_json(outcomes, "gap-proposals.json", "records-gap-proposals-v1", run_id)

        def load_items():
            doc, raw = _read_json(outcomes, "received-items.json", ri.SCHEMA, run_id)
            by_item = {}
            for item in _list(doc.get("items")):
                if type(item.get("item_id")) is str and type(item.get("original_sha256")) is str:
                    by_item.setdefault(item["item_id"], set()).add(item["original_sha256"])
            return by_item, hashlib.sha256(raw).hexdigest()
        return _count_citations(sheets, gaps, load_items)
    except (OSError, ValueError, TypeError, KeyError, RecursionError, aq.ApprovalQueueError, ce.ExportError):
        return None
    finally:
        for fd in fds:
            os.close(fd)


def _uses(row, cites):
    """How many quotes and proposals use this page as a source; None when that could not be counted."""
    return None if cites is None else cites.get((row["original_sha256"], row["page_no"]), 0)


def _cited(row, cites):
    """The source count as one sentence for the page itself; unknown is never shown as zero."""
    uses = _uses(row, cites)
    if uses is None:
        return "We could not tell whether our research uses this page."
    if uses == 0:
        return "Our research does not use this page yet."
    return "Our research uses this page in %d place%s." % (uses, "" if uses == 1 else "s")


def _ranked(rows, cites):
    """Pending first. Known counts: most cited, then lowest (or unrecorded last) confidence, then hash/page; unknown: hash/page only."""
    if cites is None:
        return sorted(rows, key=lambda r: (r["state"] != "pending", r["original_sha256"], r["page_no"]))

    def key(row):
        if row["state"] != "pending":
            return (1, 0, 0, row["original_sha256"], row["page_no"])
        value = row["confidence"]
        known = type(value) in (int, float)
        return (0, -cites.get((row["original_sha256"], row["page_no"]), 0), value if known else float("inf"),
                row["original_sha256"], row["page_no"])
    return sorted(rows, key=key)


def _confidence(row):
    value = row["confidence"]
    return "not recorded" if value is None else ("%g" % value)


def _sure(row):
    """The reading confidence (0 to 100) as G reads it: a whole number, rounded down so it never reads surer than
    recorded (92.87 is "92% sure"). The exact value stays under Technical details."""
    value = row["confidence"]
    if value is None:
        return "computer confidence not recorded"
    if type(value) in (int, float) and math.isfinite(value):
        return "computer %d%% sure" % math.floor(value)
    return "computer %s%% sure" % _confidence(row)  # an odd stored value is shown as it is, never guessed


# ---- plain words for G (AGE-3184) ---------------------------------------------------------------------------
TITLE = "Check scanned pages"
ACTIVE = "Check scanned pages"  # the System menu's name for this page
PURPOSE = ("A computer took this text from scanned pages and from files with text of their own. Compare it with the "
           "original document, then confirm or reject each page.")
CORRECTED = "Corrected by computer (you allowed this on Dec 10)"
STYLE = """
.pages{padding-left:1.1rem}.pages li{margin:.45rem 0}.tech{font-size:.9rem;color:var(--muted)}
.decide{display:grid;gap:.75rem;margin-top:1rem}.decide form{display:grid;gap:.4rem}.decide button{width:100%}
"""


def _day(value):
    """An ISO time as a Pacific calendar day ("Nov 2, 2026"); None when it is not a time."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return None if moment.tzinfo is None else console_layout.day(moment.astimezone(ZoneInfo("America/Los_Angeles")))


def _name(row, items, names=None):
    """The page as G knows it: who sent it and when, never a file hash ("Alpha pd, received Nov 02, 2026, page 1").
    names: console_page_facts.agency_names(), so the office reads by its own name (AGE-3184 census 12-15: "Slo
    sheriff", "Caltrans d5", "Slocity parking" here while Documents named the same offices); None or {} keeps the
    key read as words. A key that is not text (received items are checked only for their outer shape) is never looked
    up: it keeps the words fallback instead of breaking the list."""
    return "%s, page %d" % (_document(row, items, names), row["page_no"])


def _document(row, items, names=None):
    """The page's document as G knows it, without the page number ("Alpha pd, received Nov 02, 2026")."""
    item = items.get(row["original_sha256"]) or {}
    key = item.get("agency_id")
    named = (names or {}).get(key) if isinstance(key, str) else None
    parts = [named or console_layout.words(key) or "A document"]
    day = _day(item.get("received_at"))
    if day:
        parts.append("received " + day)
    return ", ".join(parts)


def _label(row, items):
    """The item id (or the file's short hash) for Technical details."""
    item = items.get(row["original_sha256"]) or {}
    return str(item.get("item_id") or "document " + row["original_sha256"][:12])


def status_words(row):
    note = row.get("pending_apply") or ""
    if row["state"] == "confirmed":
        return "Confirmed"
    if row["state"] == "rejected":
        return "Rejected; its text is not used"
    if row["state"] == "corrected":
        return CORRECTED
    # Who saved it is not in the note: a model check saves confirms through the same journal (ocr_model_check), so
    # the words never say "you" (#2394 review).
    if note.startswith("pending apply: ocr_confirm"):
        return "Confirmed; saved but not used yet"
    if note.startswith("pending apply: ocr_reject"):
        return "Rejected; saved but not used yet"
    if note.startswith("not applied"):
        return "Awaiting confirmation. " + console_layout.not_used(note, "Your last choice could not be used.")
    if note:
        return "Awaiting confirmation (your last choice could not be used; Technical details say why)"
    return "Awaiting confirmation"


def _open(row):
    return row["state"] == "pending" and not (row.get("pending_apply") or "").startswith("pending apply")


def complete_text(row):
    """True only when the page's whole text was exported: a page whose text is missing or cut short is never confirmed."""
    return type(row.get("text")) is str and row.get("text_truncated") is False


def _form(path, token, row, button, extra=""):
    hidden = {"csrf_token": token, "id": row["id"], "derivative_sha256": row["derivative_sha256"] or "",
              "confidence": json.dumps(row["confidence"])}
    return ('<form method="post" action="%s">%s%s<button type="submit">%s</button></form>' % (
        path, "".join('<input type="hidden" name="%s" value="%s">' % (k, esc(v)) for k, v in hidden.items()), extra,
        esc(button)))


def _shell(title, body):
    return (console_layout.start(title, ACTIVE, page_style=STYLE, task=True) + "\n".join(body) + "\n" +
            console_layout.run_details("<p>Each choice is saved here. %s</p>" % LATER) +
            console_layout.END + "\n")


def _tally(counts, waiting_said):
    """What is already decided, in words, zero counts left out (AGE-3184 census 12-15: "957 pages to check" sat over
    "957 awaiting confirmation, 88 confirmed, 0 rejected."). The waiting count only when no heading says it."""
    out = []
    if counts["pending"] and not waiting_said:
        out.append("%d page%s waiting to be checked." % (counts["pending"], "" if counts["pending"] == 1 else "s"))
    done = ["%d %s" % (counts[k], k) for k in ("confirmed", "rejected") if counts[k]]
    if done:
        out.append("Already checked: %s." % " and ".join(done))
    return " ".join(out)


def _box(heading, *sentences, button=""):
    text = " ".join(s for s in sentences if s)
    return '<section class="task"><h2>%s</h2>%s%s</section>' % (heading, "<p>%s</p>" % text if text else "", button)


def _task(counts, rows, form_ok):
    """One box: how many pages still need G and one button to the first; saved choices are not counted as waiting."""
    if not form_ok:
        return _box("Read-only copy", _tally(counts, False), "Pages can be confirmed or rejected only on the console "
                    "that saves your decisions.")
    first = next((r for r in rows if _open(r)), None)
    saved = sum(1 for r in rows if r["state"] == "pending" and not _open(r))
    saved_line = "%d choice%s saved but not used yet." % (saved, "" if saved == 1 else "s") if saved else ""
    tally = _tally(counts, True)  # each box below says how many still wait, or that none does
    if first is None:
        later = counts["pending"] - saved  # waiting pages past the list's limit: shown after the next update
        if later > 0:
            return _box("Nothing to check until the next records update", "%d more page%s %s waiting. %s here after "
                        "the next records update." % (later, "" if later == 1 else "s", "is" if later == 1 else "are",
                                                      "It shows" if later == 1 else "They show"), saved_line, tally)
        return _box("Nothing to check", saved_line, tally)
    waiting = max(counts["pending"] - saved, 1)
    return _box("%d page%s to check" % (waiting, "" if waiting == 1 else "s"), saved_line, tally,
                button='<a class="task-primary" href="/ocr-review?id=%s">Check the next page</a>' % esc(first["id"]))


def render_list(doc, items, form_ok, error=None, cites=None, names=None):
    out = ["<h1>%s</h1>" % TITLE, '<p class="purpose">%s</p>' % esc(PURPOSE)]
    if error:
        out.append('<div role="status" class="diag">The scanned pages could not be read. This is not a count of '
                   'zero. Try again after the next records update.</div>')
        out.append('<details class="tech"><summary>Technical details</summary><p>%s</p></details>' % esc(
            console_layout.coded_note("OCR pages", error)))
        return _shell(TITLE, out)
    rows = _ranked(doc["rows"], cites)
    out.append(_task(doc["counts"], rows, form_ok))
    corrected = sum(1 for row in doc["rows"] if row.get("state") == "corrected")
    if corrected:
        out.append("<p>%d of the confirmed pages were corrected by computer (you allowed this on Dec 10).</p>" % corrected)
    if doc["truncated"]:
        out.append('<p class="diag" role="status">Only the first %d waiting pages are listed; the rest appear after these are '
                   "decided and the records update again.</p>" % MAX_ROWS)
    if rows:  # with no rows the task box already says "Nothing to check"
        if cites is None:
            out.append("<p>We could not tell which pages our research uses, so the most important pages may not "
                       "come first.</p>")
        out.append('<ul class="pages">%s</ul>' % _rows(rows[:SHOWN], items, cites, names))
        # The rest stay one tap away, folded, so the page opens on the next few pages only. Pages still to check and
        # pages already checked fold apart (AGE-3184 census 12-17: "957 pages to check" sat over one "Show the other
        # 1035 pages" that mixed in the 88 confirmed), so the fold's count never disagrees with the heading's.
        rest = rows[SHOWN:]
        for part, words in (([r for r in rest if _open(r)], "Show %d more page%s to check"),
                            ([r for r in rest if not _open(r)], "Show %d page%s already checked")):
            if part:
                out.append('<details class="rest"><summary>%s</summary><ul class="pages">%s</ul></details>' % (
                    words % (len(part), "" if len(part) == 1 else "s"), _rows(part, items, cites, names)))
        out.append('<details class="tech"><summary>Technical details</summary><ul>%s</ul></details>' % "".join(
            "<li>%s: %s, page %d</li>" % (esc(_name(row, items, names)), esc(_label(row, items)), row["page_no"])
            for row in rows))
    return _shell(TITLE, out)


def _facts(row, cites):
    """What helps G pick a listed page. A page that is simply waiting says nothing about its state (the box above
    already counts them); how often our research uses the page shows only when it does."""
    status = status_words(row)
    facts = [] if status == "Awaiting confirmation" else [status]  # a choice that could not be used is still said
    facts.append(_sure(row))
    uses = _uses(row, cites)
    if uses:
        facts.append("our research uses it in %d place%s" % (uses, "" if uses == 1 else "s"))
    return " · ".join(facts)


def _rows(rows, items, cites, names=None):
    """The list items, in list order. Pages next to each other from one document (the same file, not just the same
    name) that read the same are one item: the document once, then a link to each page. AGE-3184 census 12-16
    (throwaway copy, GET only): 1,045 rows, 80 in a row reading "Caltrans District5 / Public Records Center, received
    Oct 27, 2026, page N / computer confidence not recorded"; 795 items once grouped by file."""
    groups, last = [], None
    for row in rows:
        key = (row["original_sha256"], _facts(row, cites))
        if key == last:
            groups[-1].append(row)
        else:
            groups.append([row])
        last = key
    return "".join(_row(g[0], items, cites, names) if len(g) == 1 else _group(g, items, cites, names) for g in groups)


def _row(row, items, cites, names=None):
    """One listed page: its name as the link, then only what helps G pick it."""
    return '<li><a href="/ocr-review?id=%s">%s</a><br>%s</li>' % (
        esc(row["id"]), esc(_name(row, items, names)), esc(_facts(row, cites)))


def _group(group, items, cites, names=None):
    """Several pages of one document that read the same: the document and how many pages, what they share, and a
    link to each page by its number, in page order."""
    return '<li><strong>%s, %d pages</strong><br>%s<br><span class="each">%s</span></li>' % (
        esc(_document(group[0], items, names)), len(group), esc(_facts(group[0], cites)), " · ".join(
            '<a href="/ocr-review?id=%s">Page %d</a>' % (esc(r["id"]), r["page_no"])
            for r in sorted(group, key=lambda r: r["page_no"])))


def render_page(row, items, token, cites=None, names=None):
    """token None: read-only (no form). One page: who sent it, its text and the two decisions."""
    item = items.get(row["original_sha256"]) or {}
    title = _name(row, items, names)
    # AGE-3184 census 12-15: the status line read "Awaiting confirmation · request 26-190"; the reference code does not
    # help compare a page with its text, so it sits in Technical details with the other keys.
    facts = [status_words(row)]
    out = ["<h1>%s</h1>" % esc(title), '<p role="status">%s</p>' % esc(" · ".join(facts)),
           '<p class="purpose">Compare the text below with page %d of the original document. Confirm it if it matches; '
           "reject it if it does not.</p>" % row["page_no"],
           "<p>%s. %s</p>" % (esc(_sure(row)).capitalize(), esc(_cited(row, cites)))]
    if row["state"] == "corrected":
        out.append("<h2>Corrected text</h2><p>%s</p><pre>%s</pre>" % (esc(
            "Corrected by computer: one model read the page image and a different model checked it against the image. "
            "The research reads this text for the page."), esc(row.get("corrected_text") or "")))
        out.append("<h2>What the computer first read (kept unchanged)</h2>")
    else:
        out.append("<h2>What the computer read</h2>")
    if row["text"] is not None:
        out.append("<pre>%s</pre>" % esc(row["text"]))
        if row["text_truncated"]:
            out.append('<p class="diag" role="alert">Text shortened after %d characters. Do not confirm this page: the whole '
                       "text is not shown. It can be rejected.</p>" % MAX_PAGE_TEXT)
    elif row["state"] == "pending":
        out.append('<p class="diag" role="alert">The text could not be shown. Do not confirm this page.</p>')
    else:
        out.append("<p>The text is shown only while a page is waiting.</p>")
    if _open(row) and token is not None:
        forms = []
        if complete_text(row):  # no Confirm form unless the whole text is on the page; Reject stays available
            forms.append(_form("/ocr-review/confirm", token, row, "Confirm this page",
                               '<label><input type="checkbox" name="read" value="1" required> '
                               "I compared this text with the page and it matches.</label>"))
        forms.append(_form("/ocr-review/reject", token, row, "Reject this page"))
        out.append('<div class="decide">%s</div>' % "".join(forms))
    tech = [("Item", item.get("item_id") or "not in this run's received items"), ("Agency key", item.get("agency_id")),
            ("Request reference", item.get("request_id") or None),
            ("Received at", item.get("received_at")), ("Document", row["original_sha256"][:12]),
            ("Confidence", _confidence(row)), ("Queue", BUCKET_WORDS[row["bucket"]])]
    if row["state"] == "corrected":
        tech += [("Label", ocr_review.CORRECTED_LABEL), ("Read by", row.get("corrector_model")),
                 ("Checked by", row.get("verifier_model"))]
    if row["text"] is None and row["state"] == "pending":
        tech.append(("Text", row["text_code"] or "unavailable"))
    if row.get("pending_apply"):
        tech.append(("Saved choice", row["pending_apply"]))
    out.append('<details class="tech"><summary>Technical details</summary><dl>%s</dl></details>' % "".join(
        "<dt>%s</dt><dd>%s</dd>" % (esc(k), esc(v)) for k, v in tech if v is not None))
    out.append("<p>%s</p>" % esc(NOTE))
    out.append('<p><a href="/ocr-review">Back to scanned pages</a></p>')
    return _shell(title, out)


def serve(handler):
    path = urllib.parse.urlsplit(handler.path)
    if path.path != "/ocr-review":
        return False
    args = urllib.parse.parse_qs(path.query, keep_blank_values=True)
    ident = args.get("id", [None])[0]
    if set(args) - {"id"} or len(args.get("id", [])) > 1 or (ident is not None and not PAGE_ID.fullmatch(ident)):
        handler._fail(400)
        return True
    options = handler.options
    form_ok = handler.pin is not None and handler.server.decisions_dir is not None
    token = handler.csrf_token() if form_ok else None
    try:
        doc = options["source"].ocr_pages()
    except OcrPagesError as error:
        handler._send(200, render_list(None, {}, form_ok, error.code))
        return True
    except (OSError, ValueError, KeyError, TypeError):
        handler._fail(503)
        return True
    items = _items(options["project"], options["run_id"])
    cites = _citations(options["project"], options["run_id"])
    from .console_page_facts import agency_names  # imported here: console_page_facts reaches console_export
    names = agency_names(options["project"], options["run_id"])
    if ident is None:
        handler._send(200, render_list(doc, items, form_ok, cites=cites, names=names))
        return True
    row = next((r for r in doc["rows"] if r["id"] == ident), None)
    if row is None:
        handler._fail(404)
        return True
    handler._send(200, render_page(row, items, token, cites, names))
    return True


def post(handler):
    """POST /ocr-review/confirm|reject: one page. True when the path is ours (answered either way)."""
    action = ROUTES.get(handler.path)
    if action is None:
        return False
    from . import console_journal, console_origin
    if not console_origin.request_ok(handler, post=True):
        handler._fail(403)
        return True
    if handler.pin is None or handler.server.decisions_dir is None:  # no pinned export and journal: nothing is read or decided
        handler._fail(503, REFUSED)
        return True
    fields = handler._body()
    if isinstance(fields, int):
        handler._fail(fields)
        return True
    if set(fields) != FIELDS[action]:
        handler._fail(400)
        return True
    if not hmac.compare_digest(fields["csrf_token"].encode("utf-8"), handler.server.csrf_token.encode("ascii")):
        handler._fail(403)
        return True
    if not PAGE_ID.fullmatch(fields["id"]) or (action == "ocr_confirm" and fields["read"] != "1"):
        handler._fail(400)
        return True
    if console_journal.ocr(handler, action, fields["id"], fields["derivative_sha256"], fields["confidence"]):
        handler._send(303, "", location="/ocr-review")
    return True
