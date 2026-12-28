"""Admin console Screen C: documents and findings, per agency (REC-CON-2).

Read-only view over one run's private outputs: received items (REC-AUTO-3), text state, the release-link
register (REC-LINK-1), per-asked-item dispositions (REC-AUTO-8 via REC-ITEM-1) and gap/misuse proposals
(REC-AUTO-9). Each source fails alone and is named as unavailable; nothing is created, fetched, sent or
published. Agencies, requests and the playbook are data read from those files; nothing here is specific to one
campaign. Every finding is labelled review required and not publishable. Tier order follows the playbook
(audit and search/use logs first, then policy, retention, access and sharing, then contracts).

  records documents --project P --run-id R [--agency ID] [--now ISO] [--html OUT] [--json]
Served by `records panel` at GET /documents[?agency=ID].
"""
import argparse
import json
import os
import re
import stat
import sys
import urllib.parse
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path

from . import item_tiers
from . import playbook as _pb
from .outcomes import release_links as _rl
from .outcomes import received_items as _ri
from .outcomes.reading import esc
from . import console_layout

RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
AGENCY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
MAX_BYTES = 64 * 1024 * 1024
LABEL = "Review required, not publishable until G approves a public version."
NO_AGENCY = "(not linked to an agency)"
NOT_KNOWN = "not known here"  # a page count in a console copy
OWN_TEXT = "own_text_unreviewed"  # this console's name for a saved ocr_unreviewed record that carries own_text
STATE_WORDS = {"text_reviewed": "text, checked", "ocr_flagged": "text from OCR, flagged, not visually confirmed",
               "ocr_unreviewed": "text from OCR, not visually checked",
               OWN_TEXT: "text from the file itself, not visually checked",
               "awaiting_ocr": "waiting for OCR", "could_not_be_read": "could not be read",
               "waiting": "waiting", "unknown_state": "state not recognised"}


def _read(path, schema):
    """Bounded no-symlink read of a JSON file. Returns {'state':'ok','doc':..} or {'state':'unavailable','code':..}."""
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode):
            return {"state": "unavailable", "code": "not_regular_file"}
        if info.st_size > MAX_BYTES:
            return {"state": "unavailable", "code": "too_large"}
        doc = json.loads(Path(path).read_bytes())
    except FileNotFoundError:
        return {"state": "unavailable", "code": "missing"}
    except (OSError, ValueError, RecursionError):
        return {"state": "unavailable", "code": "unreadable"}
    if type(doc) is not dict or doc.get("schema") != schema:
        return {"state": "unavailable", "code": "schema_invalid"}
    return {"state": "ok", "doc": doc}


def _aliases(path):
    """Optional operator-staged identifiers; reject the whole file on any invalid row."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("not_regular")
            stream = os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise
        with stream:
            data = stream.read(512 * 1024 + 1)
        if len(data) > 512 * 1024:
            raise ValueError("too_large")
        lines = data.decode("utf-8").replace("\r\n", "\n").split("\n")
        if lines[-1] == "":
            lines.pop()
        if not lines or lines[0] != "agency_key\talias" or len(lines) > 501:
            raise ValueError("header_or_rows")
        mapping, keys = {}, set()
        for line in lines[1:]:
            key, alias = line.split("\t")
            if not AGENCY.fullmatch(key) or not alias or len(alias) > 128 or not alias.isprintable():
                raise ValueError("field")
            if alias in mapping and mapping[alias] != key:
                raise ValueError("duplicate")
            mapping[alias] = key
            keys.add(key)
        if keys.intersection(mapping):
            raise ValueError("alias_is_key")
        return {"state": "ok", "map": mapping}
    except FileNotFoundError:
        return {"state": "absent"}
    except (OSError, ValueError):
        return {"state": "unavailable", "code": "aliases_invalid"}


def _key(model, ident):
    aliases = model.get("aliases", {})
    mapping = aliases.get("map") if isinstance(aliases, dict) and aliases.get("state") == "ok" else None
    return mapping.get(ident, ident) if isinstance(mapping, dict) else ident


def _dicts(obj, key):
    """Field absent, or a list whose members are all dicts. An explicit null or a non-list is malformed."""
    if key not in obj:
        return True
    value = obj[key]
    return type(value) is list and all(type(v) is dict for v in value)


def _opt_str(value):
    return value is None or type(value) is str


def _shape_ok(key, doc):
    """True when the fields this screen consumes have the expected types; a bad source degrades alone."""
    if key == "received":
        outside = doc.get("external_releases", [])
        if not isinstance(outside, list) or not all(_ri.valid_external(row) for row in outside):
            return False
        return _dicts(doc, "items") and all(
            all(_opt_str(i.get(k)) for k in ("agency_id", "item_id", "received_at", "original_sha256", "kind",
                                              "request_id", "ocr_review_status", "extraction_status"))
            and (i.get("findings") is None or type(i.get("findings")) is list)
            and (i.get("deadlines") is None or _dicts(i, "deadlines")
                 and all(type(d.get("date") or d.get("date_text")) is str for d in i["deadlines"]))
            for i in doc.get("items", []))
    if key == "links":
        if not _dicts(doc, "links"):
            return False
        for link in doc.get("links", []):
            ids = link.get("agency_ids")
            if ids is not None and not (type(ids) is list and all(type(a) is str for a in ids)):
                return False
            if not _dicts(link, "sources") or not (link.get("expiry") is None or type(link.get("expiry")) is dict):
                return False
            if not all(_opt_str(s.get("received_at")) for s in link.get("sources", [])):
                return False
        return True
    if key == "proposals":
        if not _dicts(doc, "agencies"):
            return False
        return all(_opt_str(b.get("agency_id")) and _dicts(b, "requests")
                   and all(_dicts(r, "proposals") and all(
                       _opt_str(p.get("confidence")) and _opt_str(p.get("proposal_id"))
                       for p in r.get("proposals", [])) for r in b.get("requests", []))
                   for b in doc.get("agencies", []))
    if key == "response":
        return _dicts(doc, "requests") and all(_dicts(r, "asks") for r in doc.get("requests", []))
    if key == "textstate":
        return _dicts(doc, "records") and all(
            "sha256" not in r or (type(r["sha256"]) is str and type(r.get("state")) is str)
            for r in doc.get("records", []))
    return True


def _tiers_ok(report):
    if type(report) is not dict or type(report.get("requests")) is not list:
        return False
    for r in report["requests"]:
        if type(r) is not dict or type(r.get("asks")) is not list or type(r.get("logs_and_audits")) is not dict:
            return False
        if not _opt_str(r.get("agency_key")) or not _opt_str(r.get("request_id")):
            return False
        if type(r["logs_and_audits"].get("line")) is not str:
            return False
        for a in r["asks"]:
            if type(a) is not dict or not all(k in a for k in ("ask_id", "state", "tier", "tier_name", "text")):
                return False
            if type(a["ask_id"]) is not str or type(a["state"]) is not str or not _opt_str(a["tier_name"]):
                return False
            if not (a.get("evidence") is None or type(a.get("evidence")) is list):
                return False
            if any(type(ev) is dict and not _opt_str(ev.get("item_id")) for ev in a.get("evidence") or []):
                return False
            if type(a["text"]) is not str or not (a.get("evidence") is None or type(a.get("evidence")) is list):
                return False
    return True


def _check_run(project, run_id):
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id) or run_id in (".", ".."):
        raise ValueError("run_id_invalid")
    return Path(os.path.abspath(project)) / "run-outputs" / run_id


def _pages(project, items, copy=False):
    """Page count per original hash from the ledger's current extraction; fails soft to {}. A console copy does not
    hold the text the pages are counted from: the count is NOT_KNOWN there, never 0."""
    try:
        from .run_stages import snapshot_ro
        processing = Path(os.path.abspath(project)) / "processing-v1"
        out = {}
        with snapshot_ro(processing / "ledger.sqlite") as db:
            import sqlite3
            db.row_factory = sqlite3.Row
            for item in items:
                digest = item.get("original_sha256")
                if item.get("extraction_status") == "current" and _ri.is_hash(digest):
                    units, found, _ = _ri._current_units(db, processing, digest)
                    out[digest] = (NOT_KNOWN if copy and "payload_outside_project_evidence" in found else
                                   len({u["page"] for u in units if isinstance(u.get("page"), int)}))
        return out
    except Exception:  # any ledger problem means "pages not recorded", never a failed screen
        return {}


def load(project, run_id, *, playbook_path=None, pages=True, source=None):
    run_dir = _check_run(project, run_id)
    outcomes = run_dir / "outcomes"
    model = {"run_id": run_id, "aliases": _aliases(Path(project) / "agency-aliases.tsv"),
             "received": _read(outcomes / "received-items.json", _ri.SCHEMA),
             "links": _read(outcomes / _rl.ARTIFACT, _rl.SCHEMA),
             "proposals": _read(outcomes / "gap-proposals.json", "records-gap-proposals-v1"),
             "response": _read(outcomes / "response-items.json", item_tiers.SCHEMA_IN),
             "textstate": _read(run_dir / "text-state.json", "records-text-state-v1"),
             "tiers": {"state": "unavailable", "code": "no_response_items"}, "pages": {}}
    for key in ("received", "links", "proposals", "response", "textstate"):
        doc = model[key].get("doc")
        if doc is not None and doc.get("run_id") != run_id:
            model[key] = {"state": "unavailable", "code": "run_mismatch"}
    for key in ("received", "links", "proposals", "response", "textstate"):
        if model[key]["state"] == "ok" and not _shape_ok(key, model[key]["doc"]):
            model[key] = {"state": "unavailable", "code": "shape_invalid"}
    if model["response"]["state"] == "ok":
        try:
            report = item_tiers.tier_report(model["response"]["doc"], _pb.load(playbook_path))
            if not _tiers_ok(report):
                raise ValueError("shape")
            model["tiers"] = {"state": "ok", "doc": report}
        except _pb.PlaybookError as error:
            model["tiers"] = {"state": "unavailable", "code": error.code}
        except (TypeError, ValueError, KeyError, AttributeError):
            model["tiers"] = {"state": "unavailable", "code": "shape_invalid"}
    if pages and model["received"]["state"] == "ok":
        model["pages"] = _pages(project, model["received"]["doc"].get("items") or [], getattr(source, "snapshot", False))
    return model


def _items(model):
    return [i for i in (model["received"].get("doc") or {}).get("items", []) if type(i) is dict]


def agencies(model):
    ids = {i.get("agency_id") for i in _items(model)}
    ids |= {a for l in (model["links"].get("doc") or {}).get("links", []) for a in l.get("agency_ids") or []}
    ids |= {a.get("agency_id") for a in (model["proposals"].get("doc") or {}).get("agencies", [])}
    ids |= {r.get("agency_key") for r in (model["tiers"].get("doc") or {}).get("requests", [])}
    return sorted({_key(model, i) for i in ids if isinstance(i, str)})


def _status(link, now):
    try:
        return _rl.status(link, now)
    except (ValueError, KeyError, TypeError):
        return "unknown", None


def text_state(record):
    """The state the pages word. The saved name ocr_unreviewed also covers a file whose own text was read; the record says
    so beside it (textstate). A file saved by an older engine has no such mark and reads as it did."""
    return OWN_TEXT if record["state"] == "ocr_unreviewed" and record.get("own_text") is True else record["state"]


def view(model, agency, now, *, detail_links=False):
    """One agency's slice (agency None = items and links not linked to any agency). Pure."""
    state = model["textstate"].get("doc")
    text_of = {r["sha256"]: text_state(r) for r in (state or {}).get("records", []) if type(r) is dict and "sha256" in r}
    answers = {}
    for ask_req in (model["tiers"].get("doc") or {}).get("requests", []):
        if _key(model, ask_req.get("agency_key")) == agency:
            for ask in ask_req["asks"]:
                if ask["state"] not in item_tiers.DONE:  # withheld, exempt, no records, unclear: not an answer
                    continue
                for ev in ask.get("evidence") or []:
                    answers.setdefault(ev.get("item_id") if type(ev) is dict else None, []).append(ask["ask_id"])
    items = []
    for item in sorted((i for i in _items(model) if _key(model, i.get("agency_id")) == agency),
                       key=lambda i: (i.get("received_at") or "9", i.get("item_id") or "")):
        digest = item.get("original_sha256")
        items.append({"item_id": item.get("item_id"), "received_at": item.get("received_at"), "kind": item.get("kind"),
                      "request_id": item.get("request_id"), "pages": model["pages"].get(digest),
                      "text_state": text_of.get(digest) if state else None,
                      "ocr_review_status": item.get("ocr_review_status"),
                      "answers_asks": sorted(set(answers.get(item.get("item_id"), []))),
                      "stated_dates": [{k: d.get(k) for k in ("date", "date_text", "year_inferred", "page", "quote")}
                                       for d in item.get("deadlines") or []],
                      "findings": len(item.get("findings") or [])})
        if item.get("public_release") is True:
            items[-1]["public_release"] = True
        if detail_links and isinstance(digest, str) and _ri.is_hash(digest):
            items[-1]["document_prefix"] = digest[:12]
    links = []
    for link in (model["links"].get("doc") or {}).get("links", []):
        ids = link.get("agency_ids") or []
        if (agency in {_key(model, ident) for ident in ids}) if agency is not None else not ids:
            status, days = _status(link, now)
            links.append({"link_id": link.get("link_id"), "host": link.get("host"), "platform": link.get("platform"),
                          "url_redacted": link.get("url_redacted"),
                          "first_seen": min((s.get("received_at") or "" for s in link.get("sources", [])), default="") or None,
                          "expiry": (link.get("expiry") or {}).get("date"), "expiry_state": link.get("expiry_state"),
                          "status": status, "days": days, "fetched": False})
    dispositions = []
    for req in (model["tiers"].get("doc") or {}).get("requests", []):
        if _key(model, req.get("agency_key")) == agency:
            dispositions.append({"request_id": req.get("request_id"), "logs_and_audits": req["logs_and_audits"]["line"],
                                 "asks": [{"ask_id": a["ask_id"], "tier": a["tier"], "tier_name": a["tier_name"],
                                           "state": a["state"], "text": a["text"]} for a in req["asks"]]})
    proposals = []
    owners = {}  # item_id -> digest; an item_id seen twice is ambiguous and links nothing
    for i in _items(model):
        owners[i.get("item_id")] = None if i.get("item_id") in owners else i.get("original_sha256")
    for block in (model["proposals"].get("doc") or {}).get("agencies", []):
        if _key(model, block.get("agency_id")) == agency:
            for req in block.get("requests", []):
                for p in req.get("proposals", []):
                    proposals.append({k: p.get(k) for k in ("proposal_id", "type", "request_id", "quote", "page",
                                                            "policy_section", "rule_ref", "confidence", "question",
                                                            "review_bucket", "review_reasons")}
                                     | {"review_state": "review required" if p.get("review_required") else "unknown",
                                        "publishable": False})
                    owner, page = owners.get(p.get("item_id")), p.get("page")
                    if (detail_links and p.get("evidence_kind") == "document" and isinstance(owner, str) and _ri.is_hash(owner)
                            and type(page) is int and page > 0):
                        proposals[-1]["page_link"] = "/page?doc=%s&p=%d" % (owner[:12], page)
    rank = {"high": 0, "medium": 1, "low": 2}
    proposals.sort(key=lambda p: (rank.get(p["confidence"], 3), p["proposal_id"] or ""))
    return {"agency_id": agency, "items": items, "release_links": links, "dispositions": dispositions,
            "findings": proposals, "label": LABEL}


def sources(model):
    return {k: ({"state": "ok"} if model[k]["state"] == "ok" else dict(model[k]))
            for k in ("received", "links", "proposals", "response", "textstate", "tiers", "aliases")
            if model.get(k, {}).get("state", "absent") != "absent"}


# ---- rendering ---------------------------------------------------------------------------------------

def _table(headers, rows, caption, *, item_prefixes=None, page_links=None, page_col=3, row_anchors=None):
    if not rows:
        return "<p>None reported in this source.</p>"
    out = ["<table><caption>%s</caption><thead><tr>%s</tr></thead><tbody>" % (
        esc(caption), "".join('<th scope="col">%s</th>' % esc(h) for h in headers))]
    for idx, row in enumerate(rows):
        cells = [esc("" if c is None else c) for c in row]
        if item_prefixes is not None and item_prefixes[idx] is not None:
            cells[1] = '<a href="/document?id=%s">%s</a>' % (esc(item_prefixes[idx]), cells[1] or "Document details")
        if page_links is not None and page_links[idx] is not None:
            cells[page_col] = '<a href="%s">%s</a>' % (esc(page_links[idx]), cells[page_col])
        start = "<tr>"
        if row_anchors is not None and row_anchors[idx] is not None:
            anchor = esc(row_anchors[idx])
            start = '<tr id="%s">' % anchor
            cells[0] = '<a href="#%s">%s</a>' % (anchor, cells[0])
        out.append(start + "".join("<td>%s</td>" % cell for cell in cells) + "</tr>")
    return "".join(out) + "</tbody></table>"


def _technical(v, numbers=None):
    """The data's own terms (ids, codes, tiers) for checking; the plain list above carries the links and anchors."""
    out = ['<details class="tech"><summary>Technical details</summary><p>Office: %s</p><p class="notice">%s</p>' % (
        esc(v["agency_id"] if v["agency_id"] is not None else NO_AGENCY), esc(v["label"]))]
    if numbers:
        out.append("<p>%s</p>" % esc("; ".join("Request %d = %s" % (n, ref) for ref, n in numbers.items())))
    out.append("<h3>Received items</h3>" + _table(
        ("Received", "Item", "Kind", "Request", "Pages", "Text state", "Answers asked items", "Findings"),
        [(i["received_at"], i["item_id"], i["kind"], i["request_id"],
          i["pages"] if i["pages"] is not None else "not recorded",
          STATE_WORDS.get(i["text_state"], i["text_state"] or "not recorded"),
          ", ".join(i["answers_asks"]) or "none matched", i["findings"]) for i in v["items"]], "Received items"))
    dates = [(i, d) for i in v["items"] for d in i["stated_dates"]]
    if dates:
        out.append("<h3>Dates they give</h3>" + _table(
            ("Date", "Item", "Page", "Read from this line"),
            [(_stated(d), i["item_id"], d["page"], d["quote"] or "not recorded") for i, d in dates], "Dates they give", page_col=2,
            page_links=["/page?doc=%s&p=%d" % (i["document_prefix"], d["page"])
                        if i.get("document_prefix") and type(d["page"]) is int and d["page"] > 0 else None for i, d in dates]))
    out.append("<h3>Release links (listed, not fetched)</h3>" + _table(
        ("Host", "Platform", "First seen", "Expiry", "Status"),
        [(l["host"], l["platform"], l["first_seen"], l["expiry"] or l["expiry_state"],
          l["status"] + (" (%dd)" % l["days"] if l["days"] is not None else "")) for l in v["release_links"]], "Release links"))
    out.append("<h3>Asked items and dispositions (tier 1 first)</h3>")
    for d in v["dispositions"]:
        out.append("<p>Request %s: %s</p>" % (esc(d["request_id"]), esc(d["logs_and_audits"])))
        out.append(_table(("Tier", "Item", "Disposition", "Asked"),
                          [("%s %s" % (a["tier"] or "-", a["tier_name"]), a["ask_id"], a["state"], a["text"][:200])
                           for a in d["asks"]], "Asked items"))
    if not v["dispositions"]:
        out.append("<p>None reported in this source.</p>")
    out.append("<h3>Findings and gap proposals</h3>" + _table(
        ("Proposal ID", "Confidence", "Type", "Request", "Page", "Quote", "Policy section", "Review state", "Question"),
        [(p["proposal_id"] or "ID unavailable", p["confidence"], p["type"], p["request_id"], p["page"], p["quote"],
          json.dumps(p["policy_section"], sort_keys=True) if p["policy_section"] else "unavailable",
          p["review_state"] + (" (list)" if p["review_bucket"] == "review_list" else "") + ", not publishable",
          p["question"]) for p in v["findings"]], "Proposals; a lead is a reason to ask, not evidence"))
    return "".join(out) + "</details>"


# ---- plain words for G (AGE-3184) ---------------------------------------------------------------------------
PURPOSE = "What each office has sent us, and which of our questions it answers. Nothing here is public."
TEXT_WORDS = {"text_reviewed": "text checked", "ocr_flagged": "scanned, flagged for a check",
              "ocr_unreviewed": "scanned, not checked yet", OWN_TEXT: "text not checked yet",
              "awaiting_ocr": "waiting to be read",
              "could_not_be_read": "could not be read", "waiting": "waiting to be read"}
TO_CHECK = frozenset({"ocr_flagged", "ocr_unreviewed", OWN_TEXT})
ASK_WORDS = {"produced": "sent", "withheld": "withheld", "exemption cited": "refused, citing an exemption",
             # "not addressed" = rating "missing": not found in the reply text read, not proof of no answer
             "no records stated": "they say no records exist", "not addressed": "not found in their reply",
             "unclear": "unclear", "not rated": "not read yet"}
LEAD_WORDS = {"high": "Strong lead", "medium": "Possible lead", "low": "Weak lead"}
# item_tiers: these ratings are a computer's reading that needs review, never a legal finding.
ANSWERS_CAVEAT = "A computer sorted these answers. A person has not checked them yet, and this is not a legal finding."
STYLE = """
.office{border-top:1px solid var(--line)}.office>summary{padding:.75rem 0}
.office ul{padding-left:1.1rem;margin:.25rem 0 .75rem}.office li{margin:.4rem 0}
.office h3{font-size:1rem;margin:.75rem 0 .25rem}.tech{font-size:.9rem;color:var(--muted)}
.alike{display:flex;flex-wrap:wrap;align-items:center;column-gap:.35rem}.alike a{justify-content:center}
"""


def _stated(d):
    """A date a document gives (received_items.deadlines) as a day, with the year only when the document gives it; its
    own words when they were not read as a date."""
    try:
        return console_layout.day(date.fromisoformat(d["date"]), not d["year_inferred"])
    except (TypeError, ValueError):
        return "“%s”" % (d["date_text"] or d["date"])


def _count(n, one, many=None):
    return "%d %s" % (n, one if n == 1 else (many or one + "s"))


def _name(agency, names=None):
    """The office as G knows it: its name from the fact sheets (names), else its key read as words."""
    if agency is None:
        return "Not linked to an office"
    from .console_page_facts import agency_name  # imported here: console_page_facts reaches console_export
    return agency_name(agency, names)


def _requests(v):
    """Each request of this office numbered 1, 2, ... in the order it first appears, so G reads "request 1", never a
    reference code (the copy check bans codes such as R-1); Technical details maps each number to its reference."""
    refs = [i["request_id"] for i in v["items"]] + [d["request_id"] for d in v["dispositions"]]
    numbers = {}
    for ref in refs:
        if ref and ref not in numbers:
            numbers[ref] = len(numbers) + 1
    return numbers


def agency_page_numbers(project, run_id, source=None):
    """{office: {request reference: its number on that office's agency page}}, or None when the request list
    cannot be read (RETURN #2289: Documents must call a request what the Agency page calls it, never its own count)."""
    from . import console_board
    try:
        model = console_board.load(project, run_id, source)
        if model["timeline"].get("state") != "ok":
            return None
        return {agency: console_board.request_numbers(console_board.agency_view(model, agency))
                for agency in console_board.agencies(model)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def _office_numbers(v, request_numbers):
    """This office's request numbers as the Agency page gives them, only for the requests this block shows. A
    request the Agency page does not list, or an unread list, gets no number ("A request"), never a guessed one.
    Material linked to no office has no agency page, so it is numbered in its own order."""
    if v["agency_id"] is None:
        return _requests(v)
    numbers = (request_numbers or {}).get(v["agency_id"]) or {}
    return dict(sorted(((ref, numbers[ref]) for ref in _requests(v) if ref in numbers), key=lambda pair: pair[1]))


def _document_words(i, numbers=None):
    """One received document in words: what and when, then the facts G needs, as (title, (fact, ...)).
    A kind the reader could not name ("other") reads "Document" (AGE-3184 live 12-15: 297 of 324 lines began "Other,")."""
    what = console_layout.words(i["kind"]) if i["kind"] and i["kind"] != "other" else "Document"
    when = console_layout.pacific_day(i["received_at"])
    title = what + (", received " + when if when else ", date not known")
    bits = []
    number = (numbers or {}).get(i["request_id"])
    if number:
        bits.append("for request %d" % number)
    if i.get("public_release") is True:
        bits.append("publicly released")
    bits += dict.fromkeys("gives the date " + _stated(d) for d in i["stated_dates"])  # with or without a request
    if i["pages"] and i["pages"] != NOT_KNOWN:
        bits.append(_count(i["pages"], "page"))
    if i["text_state"] in TEXT_WORDS:
        bits.append(TEXT_WORDS[i["text_state"]])
    if i["answers_asks"]:
        bits.append("answers " + _count(len(i["answers_asks"]), "of our questions", "of our questions"))
    if i["findings"]:
        bits.append(_count(i["findings"], "possible finding"))
    return title, tuple(bits)


def _document_lines(items, numbers=None):
    """Each received document as a line, linked to its page when it has one. Documents whose lines read exactly alike
    are said once, in first-seen order, with how many there are and a numbered link to each (AGE-3184 census 12-16:
    one office listed 22 lines reading "Document, received Oct 29, 2026 · scanned, not checked yet"; 324 lines read
    as 85). Every document keeps its own link; a line that differs in any fact stays its own line, and documents with
    no page of their own are counted on a line apart, so every number on a line opens a document."""
    groups = {}
    for i in items:
        prefix = i.get("document_prefix")
        groups.setdefault((_document_words(i, numbers), bool(prefix)), []).append(prefix)
    out = []
    for ((title, bits), linked), prefixes in groups.items():
        facts = "".join(" · " + esc(b) for b in bits)
        if len(prefixes) == 1:
            text = esc(title)
            if linked:
                text = '<a href="/document?id=%s">%s</a>' % (esc(prefixes[0]), text)
            out.append("<li>%s%s</li>" % (text, facts))
            continue
        opens = ""
        if linked:
            opens = '<span class="alike">Open: %s</span>' % " ".join(
                '<a href="/document?id=%s" aria-label="Open document %d of %d">%d</a>' % (esc(p), n, len(prefixes), n)
                for n, p in enumerate(prefixes, 1))
        out.append("<li>%s%s · %d like this.%s</li>" % (esc(title), facts, len(prefixes), opens))
    return "".join(out)


def _link_words(l):
    """One download link as G reads it: the site, then when it stops working."""
    status, days = l["status"], l["days"]
    if status == "expired":
        when = "expired"
    elif status in ("active", "expiring_soon") and days is not None:
        when = "expires " + ("today" if days == 0 else "in " + _count(days, "day"))
    elif status == "expiry_unknown":
        when = "no end date given"
    else:
        when = "end date not known"
    host = l["host"]
    # A malformed host (a list or object passes the shape check) reads as an unnamed site, never breaks the page.
    return host if type(host) is str and host else "A download site", when


def _link_lines(links):
    """Links that read the same (same site, same end date) are said once with how many there are, in first-seen
    order (AGE-3184 live census 12-15: one office listed the same site 32 times). Nothing is lost: the lines carry
    no link, since we never open them."""
    counts = Counter(_link_words(l) for l in links)
    out = []
    for site, when in dict.fromkeys(_link_words(l) for l in links):
        n = counts[(site, when)]
        out.append("<li>%s%s · %s</li>" % (esc(site), " · %d links" % n if n > 1 else "", esc(when)))
    return "".join(out)


def _answers(d, numbers=None, only=False):
    asks = d["asks"]
    sent = sum(a["state"] in item_tiers.DONE for a in asks)
    number = (numbers or {}).get(d["request_id"])
    head = "%s of %s answered." % (sent, _count(len(asks), "question"))
    if not (only and number):
        head = "%s: %s" % ("Request %d" % number if number else "A request", head)
    rows = "".join("<li>%s · %s</li>" % (esc(a["text"][:200] or "A question"), esc(ASK_WORDS.get(a["state"], "not read yet")))
                   for a in asks)
    return "<p>%s</p><ul>%s</ul>" % (esc(head), rows) if rows else "<p>%s</p>" % esc(head)


def _anchor(p, proposal_ids):
    return ' id="proposal-%s"' % esc(p["proposal_id"]) if p["proposal_id"] in proposal_ids else ""


def _lead(p, proposal_ids):
    return "<li%s>%s</li>" % (_anchor(p, proposal_ids), _lead_words(p, link=True))


def _lead_words(p, link, alike=1):
    """A lead's line; link=False says its page without the link, and alike > 1 says how many leads read like it
    (a line standing for several alike leads: "Weak lead, 24 like this.")."""
    page = ""
    if p["page"] is not None:
        page = "page %s" % esc(p["page"])
        if link and p.get("page_link"):
            page = '<a href="%s">%s</a>' % (esc(p["page_link"]), page)
        page = " (%s)" % page
    quote = '“%s”%s' % (esc(p["quote"]), page) if p["quote"] else ("A passage" + page if page else "")
    label = LEAD_WORDS.get(p["confidence"], "Lead") + (", %d like this" % alike if alike > 1 else "")
    parts = ["<strong>%s.</strong>" % esc(label), quote,
             esc(p["question"]) if p["question"] else "", "Not proven: review required."]
    return " ".join(part for part in parts if part)


def _lead_lines(findings, proposal_ids):
    """Each lead as a line, in list order. Leads whose lines read exactly alike are said once, where the first one
    sits, with how many there are and a numbered link to each one's page (AGE-3184 census 12-16, throwaway copy, GET
    only: one office listed 48 leads reading as 2 lines, the same quote and page in 24 alike documents each). Every
    lead keeps its page link and its anchor (on its number); leads with no page link are counted on a line apart."""
    groups = {}
    for p in findings:
        groups.setdefault((_lead_words(p, link=False), bool(p.get("page_link"))), []).append(p)
    out = []
    for (_, linked), group in groups.items():
        if len(group) == 1:
            out.append(_lead(group[0], proposal_ids))
            continue
        if linked:
            opens = '<span class="alike">Open: %s</span>' % " ".join(
                '<a%s href="%s" aria-label="Open lead %d of %d">%d</a>' % (
                    _anchor(p, proposal_ids), esc(p["page_link"]), n, len(group), n)
                for n, p in enumerate(group, 1))
        else:
            opens = "".join("<span%s></span>" % _anchor(p, proposal_ids) for p in group if _anchor(p, proposal_ids))
        out.append("<li>%s%s</li>" % (_lead_words(group[0], link=False, alike=len(group)), opens))
    return "".join(out)


def render_agency(v, *, proposal_ids=frozenset(), opened=False, request_numbers=None, names=None):
    """One office as a folded block: a one-line summary, then documents, download links, answers and leads.
    request_numbers: agency_page_numbers(); None means the Agency page's numbering is not known.
    names: console_page_facts.agency_names(), the offices' own names; None or {} keeps the key read as words."""
    name = _name(v["agency_id"], names)
    numbers = _office_numbers(v, request_numbers)
    # AGE-3184 live 12-15: every one of an office's 23 lines said "for request 1" when the Agency page lists only that
    # one request. Then the number tells G nothing, so no line says it; Technical details still maps it. A line for a
    # request the Agency page does not list, or with no request at all, keeps the others numbered, so the two never
    # read alike (RETURN #2467: a document with no request must not read as the sole request's).
    listed = (request_numbers or {}).get(v["agency_id"]) or {}
    refs = [i["request_id"] for i in v["items"]] + [d["request_id"] for d in v["dispositions"]]
    only = v["agency_id"] is not None and len(listed) == 1 and all(ref and ref in listed for ref in refs)
    check = sum(1 for i in v["items"] if i["text_state"] in TO_CHECK)
    counts = [_count(len(v["items"]), "document")] + (["%d to check" % check] if check else [])
    if v["findings"]:
        counts.append(_count(len(v["findings"]), "possible finding"))
    out = ['<details class="office"%s><summary><strong>%s</strong> · %s</summary>' % (
        " open" if opened else "", esc(name), " · ".join(esc(c).replace(" ", "&nbsp;") for c in counts))]
    out.append("<h3>Documents</h3>" + ("<ul>%s</ul>" % _document_lines(v["items"], {} if only else numbers)
                                       if v["items"] else "<p>None received.</p>"))
    if v["release_links"]:
        out.append("<h3>Download links they sent</h3><p>We list these; we do not open them.</p><ul>%s</ul>"
                   % _link_lines(v["release_links"]))
    if v["dispositions"]:
        out.append("<h3>What they answered</h3><p>%s</p>" % esc(ANSWERS_CAVEAT)
                   + "".join(_answers(d, numbers, only) for d in v["dispositions"]))
    if v["findings"]:
        out.append("<h3>Possible findings</h3><p>A lead is a reason to ask, not proof.</p><ul>%s</ul>"
                   % _lead_lines(v["findings"], proposal_ids))
    out.append(_technical(v, numbers))
    return "".join(out) + "</details>"


def _task(views, received_ok=True):
    """The one task box: what arrived, and one button to the pages still to check, called scanned only when all are.

    It never says "no documents" or "nothing to check" when the list it would rest on could not be read."""
    if not received_ok:
        return ('<section class="task"><h2>Documents could not be loaded</h2><p>We cannot say what arrived. '
                'Check the original records before acting.</p></section>')
    docs = sum(len(v["items"]) for v in views)
    offices = sum(1 for v in views if v["items"] and v["agency_id"] is not None)
    check = sum(1 for v in views for i in v["items"] if i["text_state"] in TO_CHECK)
    unknown = sum(1 for v in views for i in v["items"] if i["text_state"] not in TEXT_WORDS)
    if not docs:
        return '<section class="task"><h2>No documents yet</h2><p>Nothing has been received in this update.</p></section>'
    text = "%s from %s." % (_count(docs, "document"), _count(offices, "office"))
    if unknown:
        text += " We could not tell whether %s %s checking." % (_count(unknown, "document"),
                                                               "needs" if unknown == 1 else "need")
    if not check:
        if not unknown:
            return '<section class="task"><h2>Documents received</h2><p>%s Nothing to check.</p></section>' % esc(text)
        return ('<section class="task"><h2>Documents received</h2><p>%s</p>'
                '<a class="task-primary" href="/ocr-review">Check scanned pages</a></section>' % esc(text))
    own = any(i["text_state"] == OWN_TEXT for v in views for i in v["items"])
    kind, lead, button = (("document", "Text", "Check pages") if own else
                          ("scanned document", "Scanned text", "Check scanned pages"))
    return ('<section class="task"><h2>%s to check</h2><p>%s %s is not checked until you look at it.</p>'
            '<a class="task-primary" href="/ocr-review">%s</a></section>'
            % (esc(_count(check, kind)), esc(text), lead, button))


def _outside(model, agency=...):
    return [r for r in (model["received"].get("doc") or {}).get("external_releases", [])
            if agency is ... or r["agency_id"] == agency]


def _campaign_selection(model, agency):
    if agency is ...:
        return agencies(model) + [None]
    if _outside(model, agency) and _key(model, agency) not in agencies(model):
        return []
    return [agency]


def _outside_section(model, rows, names):
    """Index once. The main page need not load pages or build a local office view for every release."""
    groups = {}
    for row in rows:
        groups.setdefault(row["agency_id"], []).append(row)
    states = {r["sha256"]: text_state(r) for r in (model["textstate"].get("doc") or {}).get("records", [])
              if "sha256" in r}
    out = ['<section id="outside"><h2>Releases outside this campaign</h2>',
           '<p>%s from %s, released to other requesters. Separate from our requests and letters.</p>' %
           (_count(len(rows), "document"), _count(len(groups), "office"))]
    for office, records in sorted(groups.items()):
        out.append('<details class="office"><summary>%s · %s</summary><ul>' %
                   (esc(_name(office, names)), _count(len(records), "document")))
        for row in records:
            code = states.get(row["sha256"])
            state = "text extracted" if code == "text_reviewed" else STATE_WORDS.get(code, "text status unknown")
            out.append('<li>Document %s · %s · reading reference %s</li>' %
                       (esc(row["sha256"][:12]), esc(state), esc(row["reading_sha256"][:12])))
        out.append("</ul></details>")
    return "\n".join(out + ["</section>"])


def render(model, now, agency=..., *, detail_links=False, request_numbers=None, names=None):
    """agency=... means all agencies (plus unlinked material); a string or None selects one.
    request_numbers: agency_page_numbers(), so each request reads as the Agency page numbers it."""
    chosen = _campaign_selection(model, agency)
    notes = ["<p class=\"diag\" role=\"status\">%s</p>" % esc(console_layout.unavailable_note(*console_layout.plain([k]), s.get("code")))
             for k, s in sources(model).items() if s["state"] != "ok"]
    # Count across the run before filtering. A hidden duplicate remains ambiguous.
    counts = Counter(p.get("proposal_id")
                     for block in (model["proposals"].get("doc") or {}).get("agencies", [])
                     for req in block.get("requests", []) for p in req.get("proposals", []))
    proposal_ids = frozenset(ident for ident, count in counts.items() if ident and count == 1 and AGENCY.fullmatch(ident))
    views = [view(model, a, now, detail_links=detail_links) for a in chosen]
    # Material linked to no office shows only when there is some; one office opens on its own.
    shown = [v for v in views if v["agency_id"] is not None or v["items"] or v["release_links"] or v["findings"]
             or v["dispositions"]]
    # Offices in the order of the names G reads, as on Review past requests (AGE-3184 census 12-17: sorted by key,
    # "City of Arroyo Grande" came before "Atascadero" and "City of Grover Beach" after "County Public Works").
    # Material linked to no office stays last; two offices with one name keep their key order.
    shown.sort(key=lambda v: (v["agency_id"] is None, _name(v["agency_id"], names).casefold() if v["agency_id"]
                              is not None else "", v["agency_id"] or ""))
    body = [render_agency(v, proposal_ids=proposal_ids, opened=len(shown) == 1, request_numbers=request_numbers,
                          names=names) for v in shown]
    outside = _outside(model, agency)
    purpose = ("Documents from each office, including releases to other requesters. Nothing here is public."
               if outside or any(i.get("public_release") for v in shown for i in v["items"]) else PURPOSE)
    task = _task(views, received_ok=model["received"]["state"] == "ok")
    if outside:
        task = ('<h2>Our campaign</h2>' + task if shown else "") + '<p><a href="#outside">Outside releases</a></p>'
    head = [console_layout.start("Documents and findings", "Documents", task=True, page_style=STYLE),
            "<h1>Documents and findings</h1>", '<p class="purpose">%s</p>' % esc(purpose),
            task]
    # AGE-3184 census 12-16: the box read "Run run_.... Review required, not publishable until G approves a public
    # version. Nothing is fetched, sent or published." In G's words now; the run stays for checking.
    details = ('<p>Nothing here is public until you approve a public version. Nothing is sent or published from this '
               'page.</p>%s<details class="tech"><summary>Technical details</summary><p>Run %s. %s</p></details>' % (
                   '<p><a href="/holds">Holds</a></p>' if detail_links else "", esc(model["run_id"]), esc(LABEL)))
    return "\n".join(head + notes + ['<section class="task-list" aria-label="Offices">'] + body + ["</section>",
                     *([_outside_section(model, outside, names)] if outside else []),
                     console_layout.run_details(details), "</main></body></html>"]) + "\n"


# ---- panel seam and CLI ------------------------------------------------------------------------------

def serve(handler):
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(handler.path).query)
    agency = query.get("agency", [...])[0]
    if agency is not ... and not AGENCY.fullmatch(agency):
        return handler._fail(400)
    options = handler.options
    try:
        model = load(options["project"], options["run_id"], source=options.get("source"))
    except ValueError:
        return handler._fail(503)
    if agency is not ... and _key(model, agency) not in agencies(model) and not _outside(model, agency):
        return handler._fail(404, "Unknown agency")
    from .console_page_facts import agency_names
    handler._send(200, render(model, datetime.now(timezone.utc), agency, detail_links=True,
                              request_numbers=agency_page_numbers(options["project"], options["run_id"], options.get("source")),
                              names=agency_names(options["project"], options["run_id"])))


def main(argv=None):
    parser = argparse.ArgumentParser(prog="records documents", description="Screen C: documents and findings per agency. Read only.")
    parser.add_argument("--project", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--agency")
    parser.add_argument("--now", help="ISO-8601 clock override")
    parser.add_argument("--html", help="write the page to this new file")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        now = datetime.fromisoformat(args.now.replace("Z", "+00:00")) if args.now else datetime.now(timezone.utc)
        if now.tzinfo is None:
            raise ValueError("now_invalid")
        if args.agency is not None and not AGENCY.fullmatch(args.agency):
            raise ValueError("agency_invalid")
        model = load(args.project, args.run_id)
    except ValueError as error:
        print("records documents: refused " + (str(error) or "now_invalid"), file=sys.stderr)
        return 2
    chosen = _campaign_selection(model, args.agency or ...)
    if args.html:
        text = render(model, now, args.agency if args.agency else ...,
                      request_numbers=agency_page_numbers(args.project, args.run_id))
        try:
            with open(args.html, "x", encoding="utf-8") as stream:
                stream.write(text)
        except OSError:
            print("records documents: refused html_output", file=sys.stderr)
            return 2
        return 0
    result = {"run_id": args.run_id, "sources": sources(model), "review_required": True, "publishable": False,
              "agencies": [view(model, a, now) for a in chosen]}
    if outside := _outside(model, args.agency or ...):
        result["external_releases"] = outside
    if args.json:
        print(json.dumps(result, sort_keys=True))
        return 0
    if outside:
        print("Outside releases: %d documents from %d offices" % (len(outside), len({r["agency_id"] for r in outside})))
    for s, state in result["sources"].items():
        if state["state"] != "ok":
            print("source %s unavailable (%s)" % (s, state.get("code")))
    for v in result["agencies"]:
        print("%s: %d items, %d release links, %d requests rated, %d proposals  [%s]" % (
            v["agency_id"] or NO_AGENCY, len(v["items"]), len(v["release_links"]), len(v["dispositions"]),
            len(v["findings"]), "review required, not publishable"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
