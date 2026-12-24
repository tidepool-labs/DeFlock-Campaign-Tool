"""Read-only placement headers and draft warnings; no mailbox access or approval."""
import hashlib
import re
from datetime import date

from . import approval_queue
from .outcomes.reading import esc

from . import draft_residue, draft_templates, mail_drafts


def preview(project, row):
    """Inspect a queue row using placement's thread and header rules.

    Attachments are evidence metadata only: build_message sends a plain-text letter.
    Missing inputs are display values, not permission to place or send a draft.
    """
    if row.get("kind") in draft_templates.REVIEW_COPY_KINDS:
        return {"to": None, "to_note": "Review copy only", "from": None, "from_note": "Not mail",
                "subject": None, "threaded": False, "attachments": [],
                "residue": draft_residue.codes(row["body"]), "body_header_lines": []}
    imported = row.get("kind") == "correspondence-draft"
    envelope = None
    try:
        if imported:
            envelope, thread, reason = mail_drafts.correspondence_envelope(project, row)
        else:
            thread, reason = mail_drafts._thread_for(project, row)
    except mail_drafts.MailDraftError as error:
        thread, reason = None, error.code
    if imported:
        to_note = ("operator-checked " + envelope["recipient_basis"]["source_type"] if envelope else
                   str(reason) + ": placement will refuse until envelope provenance is resolved")
    elif thread is not None:
        to_note = "from the agency's last message in this thread"
    else:
        to_note = "no thread found (%s)" % reason
        to_note += (": placement will refuse until thread provenance is resolved"
                    if reason.startswith("thread_provenance_")
                    else ": placement will be unthreaded")
    evidence = row.get("evidence") or {}
    attachments = evidence.get("attachments") if isinstance(evidence, dict) else None
    if not (isinstance(attachments, list) and all(
            isinstance(item, dict) and isinstance(item.get("name"), str)
            and ("sha256" not in item or isinstance(item["sha256"], str))
            for item in attachments)):
        attachments = []
    to = (thread.get("reply_to") or None) if thread is not None else None
    subject = mail_drafts._subject(thread, row)
    if imported:
        to = envelope["to"] if envelope else None
        subject = envelope["subject"] if envelope else None
    return {
        "to": to,
        "to_note": to_note, "from": None, "from_note": "set by the Drafts mailbox config",
        "subject": subject,
        "threaded": thread is not None,
        "attachments": [{key: item[key] for key in ("name", "sha256") if key in item}
                        for item in attachments],
        "residue": draft_residue.codes(row["body"]),
        "body_header_lines": [n for n, line in enumerate(row["body"].splitlines()[:15], 1)
                              if re.match(r"^(To|Subject|From):", line)],
    }


REFRESH = "Who it goes to and its sources show after the next update"


def evidence_sha256(row):
    return hashlib.sha256(approval_queue._canon(row["evidence"]).encode("utf-8")).hexdigest()


_ROW_ITEM_UNSET = object()


def received_source(evidence, row_item_id=_ROW_ITEM_UNSET):
    """The received-item citation a reply draft was rendered from (``draft_templates.render`` keeps it in
    ``evidence["kind_basis"]``): ``{item_id, page, quote}`` or, for an unpaginated mail text part (REC-MAIL-CITE-1),
    ``{item_id, page: None, part, quote}``. None when the row carries no such citation; a malformed one is never
    repaired, guessed or given a page. With ``row_item_id`` (the queue row's own ``item_id``), a citation naming any
    other received item is malformed too: the page never shows a passage from an item the draft does not answer."""
    if not isinstance(evidence, dict) or "kind_basis" not in evidence:
        return None
    basis, item_id = evidence.get("kind_basis"), evidence.get("item_id")
    if basis == {"page": None, "quote": None}:
        return None  # an uncited ("other") item: nothing to show, and no draft is rendered from it
    if not isinstance(basis, dict) or "item_id" in basis:
        return {"invalid": True}
    if row_item_id is not _ROW_ITEM_UNSET and item_id != row_item_id:
        return {"invalid": True}
    out = {"item_id": item_id, **basis}
    return out if _received_ok(out) else {"invalid": True}


def _received_ok(source):
    # Exactly a paged {item_id, page, quote} or a part {item_id, page: None, part, quote}: an absent "page" key is
    # never read as None, so a hand-edited object cannot pass as a part citation.
    if not isinstance(source, dict) or set(source) not in ({"item_id", "page", "quote"},
                                                           {"item_id", "page", "part", "quote"}):
        return False
    item_id = source.get("item_id")
    return (isinstance(item_id, str) and draft_templates._SHA.fullmatch(item_id) is not None
            and draft_templates._cited({k: v for k, v in source.items() if k != "item_id"}))


def _received_html(source):
    if not _received_ok(source):
        return "<p>Cannot show what this reply answers: the letter's link to their message is broken.</p>"
    where = ("their email (text part %s; an email has no page numbers)" % source["part"] if "part" in source
             else "page %d of what they sent" % source["page"])
    return ("<p>This reply answers %s. They wrote:</p><blockquote>%s</blockquote>" % (esc(where), esc(source["quote"])))


def _letter(project, row):
    """The digest a tap on "send" names; None for a letter that cannot be built, or of another kind."""
    try:
        return (mail_drafts.letter_digest(row, mail_drafts._thread_for(project, row)[0])
                if row["kind"] == approval_queue.CORRESPONDENCE else None)
    except mail_drafts.MailDraftError:
        return None


def review_context(project, row):
    """Prepare non-secret display facts on the owning host; never a placement override.

    send_ready means resolved recipient context only, not approval or permission to send.
    """
    prepared = preview(project, row)
    evidence = row["evidence"]
    target = evidence.get("target")
    return {"source_project_id": approval_queue._project_id(project), "queue_id": row["id"],
            "revision": row["revision"], "evidence_sha256": evidence_sha256(row), "letter": _letter(project, row),
            "recipient": prepared["to"], "target": target, "subject": prepared["subject"],
            "citations": evidence.get("citations"),
            "received_source": received_source(evidence, row.get("item_id")),
            "why": evidence.get("why") or " ".join(str(evidence.get(k) or "") for k in
                                                     ("clock_kind", "clock_date")).strip(),
            "limits": evidence.get("limits"),
            "source_attachment_sha256": evidence.get("source_attachment_sha256"),
            "source_section": evidence.get("source_section"),
            "send_ready": bool(prepared["to"]) and row["kind"] not in draft_templates.NON_MAIL_KINDS,
            "reason": "Not mail: review only" if target else prepared["to_note"],
            "preview": prepared}


# Plain words for the letter's context (AGE-3184, G 12-12: no codes or internal labels on G's pages). The data and
# every caveat are unchanged; hashes, file sections, source addresses and the exact citation lines sit in a closed
# Technical details box.
TARGET_WORDS = {"website": "Website", "page": "Page", "section": "Part of the page"}
TYPE_WORDS = {"original": "Original record", "tracker": "Our tracker", "public": "Public record",
              "timeline": "Our own notes"}
CHECK_WORDS = {"verified": "Checked", "unverified": "Not checked", "tracker-only": "Only in our tracker, not checked "
               "against the original", "missing-original": "We do not have the original"}
CITE_KNOWN = ("locator", "source_type", "verification", "as_of", "limits", "source_id")


def _words(text):
    return str(text).replace("_", " ").replace("-", " ")


# Notes written with a letter (why it is sent, where a record sits, its limits) may carry our own working references:
# task numbers, file fingerprints, saved-mail ids and note file names. On G's page they read as plain stand-ins or
# are left out; every other word, caveat included, stays as written, and the note as written sits in Technical
# details whenever anything was changed (AGE-3184, G 12-12).
_HEX = r"\b(?=[0-9a-f]*[0-9])(?=[0-9a-f]*[a-f])[0-9a-f]{7,}\b"
# A draft is named by the start of its id and its revision ("d3f2527c r0"). The id start can be all digits
# ("91409083 r0" on the live Home page 12-15), which _HEX alone does not catch; the revision mark says it is ours.
_DRAFT = r"(?<![\w.@/-])[0-9a-f]{7,}\s+r\d+\b"
_REF = r"(?:AGE-\d+(?:\s?§\s?\d+)?|%s|%s(?:\s+r\d+)?|run_\w+)" % (_DRAFT, _HEX)
_NOTE_SWAPS = (
    (re.compile(r"\b(replaces|supersedes)\s+%s" % _DRAFT, re.I), r"\1 an earlier draft"),
    (re.compile(r"(?:\b(?:PDF|file)\s+)?\bsha256[:\s]+[0-9a-f]{16,}\b", re.I), ""),
    (re.compile(r"\bin (?:the )?(?:mail )?export run_\w+"), "in our saved mail"),
    (re.compile(r"\s*\(\s*%s(?:[\s,;]+%s)*\s*\)" % (_REF, _REF)), ""),
    (re.compile(r"(?<![\w.@/:-])(?:[\w.-]+/)*[\w.-]+\.(?:md|json|jsonl|csv|tsv|txt|yaml|py)\b(?![@/])"),
     "our research notes"),
    (re.compile(r"\bAGE-\d+(?:\s?§\s?\d+)?"), "our task notes"),
    (re.compile(r"\bKB \d+\b"), "our research notes"),
    # AGE-3184 live census 12-17: a record's place read "741 rows, Nov 15 to Dec 14 2026 UTC" on Home. G's rule
    # names "UTC" as a code to replace with plain words; the time zone itself is a caveat and stays.
    (re.compile(r"\bUTC\b"), "(world standard time)"),
)
# A code left after the stand-ins: a fingerprint, a saved-mail id, or an underscore name with a digit in it.
_LEFT_IN = re.compile(r"%s|(?:%s|\brun_\w+)(?:\s+r\d+\b)?|(?<![\w.@/-])[A-Za-z]+_[A-Za-z0-9_]*\d[A-Za-z0-9_]*\b(?![@.]\w|/)"
                      % (_DRAFT, _HEX))
# An underscore name of words only (``not_verified``) is a caveat or status: it reads as its words, never as a code.
_WORDS_JOINED = re.compile(r"(?<![\w.@/-])[A-Za-z]+(?:_[A-Za-z]+)+\b(?![@.]\w|/)")
# An email address or web address is the custodian's, not ours: no stand-in ever touches any part of one.
_ADDRESS = re.compile(r"\b(?:https?://|www\.)[^\s<>()\"']*[^\s<>()\"'.,;:!?]|[\w.+-]+@[\w-]+(?:\.[\w-]+)+", re.I)


def _plain_part(text):
    for pattern, words in _NOTE_SWAPS:
        text = pattern.sub(words, text)
    text = _LEFT_IN.sub("one of our references", text)
    return _WORDS_JOINED.sub(lambda m: m.group(0).replace("_", " "), text)


def plain_note(text):
    """(text in plain words, True when that differs from the note as written). No word is dropped: a code left after
    the stand-ins reads "one of our references", a word-only underscore name reads as its words, so every caveat
    stays; email and web addresses are kept exactly; a note of codes only is None."""
    original = str(text)
    parts, last = [], 0
    for found in _ADDRESS.finditer(original):
        parts += [_plain_part(original[last:found.start()]), found.group(0)]
        last = found.end()
    out = "".join(parts + [_plain_part(original[last:])])
    out = re.sub(r"\s+([,;.])", r"\1", re.sub(r"\s{2,}", " ", out))
    out = re.sub(r"[;,]\s*(?=[.;]|$)", "", out)
    out = re.sub(r"^[\s;,.]+", "", out).strip()
    changed = out != original.strip()
    out = out[:1].upper() + out[1:] if changed and not _ADDRESS.match(out) else out
    return (out or None), changed


def _plain(text, fallback):
    """The note in plain words; ``fallback`` only when nothing but our own references was in it."""
    words, changed = plain_note(text)
    return words or (fallback if changed else str(text))


def _date_words(value):
    try:
        day = date.fromisoformat(str(value)[:10])
    except ValueError:
        return str(value)
    return "%s %d, %d" % (day.strftime("%b"), day.day, day.year)


def _note(reason):
    """The address note in words, and the code it replaced (for Technical details), or the note as given."""
    if not reason:
        return None, None
    text = str(reason)
    if text in ("Not mail: review only", "Review copy only"):
        return "Not an email. It is for review only.", None
    if text == "from the agency's last message in this thread":
        return "Address taken from their last email in this conversation.", None
    if text.startswith("operator-checked "):
        return "We checked this address by hand (%s)." % _words(text[len("operator-checked "):]), None
    if text.endswith(": placement will refuse until envelope provenance is resolved"):
        return "It cannot go to your Drafts folder yet: its address is not confirmed.", text
    if text.endswith(": placement will refuse until thread provenance is resolved"):
        return "It cannot go to your Drafts folder yet: the earlier emails with them are not confirmed.", text
    if text.endswith(": placement will be unthreaded"):
        return "No earlier email with them was found, so it will start a new conversation.", text
    return text, None


def _citation_line(citation):
    """One record the letter relies on, in words. Every caveat stays visible; unknown fields are shown as given,
    our own working references in them as plain stand-ins (plain_note; the exact line is in Technical details)."""
    parts = [_plain(citation["locator"], "Place in the record is under Technical details") if citation.get("locator")
             else "Place in the record not given"]
    kind = citation.get("source_type")
    parts.append(TYPE_WORDS.get(kind, _words(kind).capitalize()) if kind else "Kind of record not given")
    check = citation.get("verification")
    check = CHECK_WORDS.get(check, _words(check).capitalize()) if check else "Not checked"
    parts.append(check + (", as of " + _date_words(citation["as_of"]) if citation.get("as_of") else
                          ", date not given" if "as_of" in citation else ""))
    limits = _plain(citation["limits"], "") if citation.get("limits") else None
    if limits:
        parts.append(limits.rstrip("."))
    # A file fingerprint (original_sha256 and the like) is a code, not words: it stays in Technical details only.
    parts += ["%s: %s" % (_words(k).capitalize(), _plain(v, "see Technical details") if v is not None else "not given")
              for k, v in citation.items() if k not in CITE_KNOWN and not str(k).endswith("sha256")]
    return ". ".join(parts) + "."


def _raw_citation(citation):
    # The exact typed provenance, kept for checking: every key and value, a missing value as "not supplied".
    return ('; '.join('%s: %s' % (k, v if v is not None else 'not supplied') for k, v in citation.items())
            if isinstance(citation, dict) else str(citation))


def context_html(context):
    """Shared index/detail presentation; source strings are always escaped."""
    if context is None:
        return '<section class="review-context"><p role="status">%s</p></section>' % REFRESH
    out = ['<section class="review-context"><h2>Who it goes to and what it is based on</h2><dl>']
    target = context.get("target")
    fields = [(TARGET_WORDS.get(k, _words(k).capitalize()), v) for k, v in target.items()] if target else [
        ("To", context.get("recipient") or "Not known yet"),
        ("Email address", "Found. You still send it yourself." if context.get("send_ready") else "Not ready to email")]
    note, note_code = _note(context.get("reason"))
    why, why_changed = plain_note(context["why"]) if context.get("why") else (None, False)
    fields += [("Subject", context.get("subject") or "Not given")] + ([("Note", note)] if note else [])
    # AGE-3184: no reason on record leaves the row out ("Why: Not given" did not help G act). A reason of codes only
    # (plain_note None) still says where it is.
    fields += [("Why", why or "It is under Technical details.")] if context.get("why") else []
    for label, value in fields:
        out.append('<dt>%s</dt><dd>%s</dd>' % (esc(label), esc(value)))
    out.append('</dl><h3>Records it relies on</h3>')
    tech = [("Address note", note_code)] if note_code else []
    tech += [("Why, as written", context["why"])] if why_changed else []
    tech += [(key, context[key]) for key in ("source_attachment_sha256", "source_section") if context.get(key)]
    source = context.get("received_source")
    if source is not None:
        out.append(_received_html(source))
        if _received_ok(source):
            tech.append(("Received item", source["item_id"][:12]))
    citations = context.get("citations")
    if citations is None:
        if source is None:
            out.append('<p>Sources not given: the letter came with no list of records.</p>')
    elif not isinstance(citations, list):
        out.append('<p>The list of records cannot be read.</p>')
    elif not citations:
        out.append('<p>The letter lists no records.</p>')
    else:
        # AGE-3184 live census 12-15: two records with the same place, kind and check ("item 1. Public record.
        # Checked, as of Apr 20, 2021.") read as one line said twice. A line is said once, in first-seen order, with
        # how many records read that way; each record stays apart under Technical details.
        lines = {}
        for citation in citations:
            # Preserve typed provenance and all caveats, including missing-original/tracker-only facts.
            line = (_citation_line(citation) if isinstance(citation, dict) else
                    _plain(citation, "Under Technical details."))
            lines[line] = lines.get(line, 0) + 1
        out.append('<ul>')
        for line, count in lines.items():
            out.append('<li>%s</li>' % esc(line if count == 1 else "%d records: %s" % (count, line)))
        out.append('</ul>')
        tech += [("Record %d" % n, _raw_citation(c)) for n, c in enumerate(citations, 1)]
    limits = context.get("limits") or []
    shown = []
    for n, limit in enumerate(limits if isinstance(limits, list) else [limits], 1):
        shown.append(_plain(limit, "A limit of this letter is under Technical details."))
        tech += [("Limit %d, as written" % n, limit)] if plain_note(limit)[1] else []
    if tech:
        out.append('<details class="tech"><summary>Technical details</summary><dl>%s</dl></details>' % "".join(
            '<dt>%s</dt><dd>%s</dd>' % (esc(label), esc(value)) for label, value in tech))
    out += ['<p>%s</p>' % esc(words) for words in shown]
    return "\n".join(out + ['</section>'])
