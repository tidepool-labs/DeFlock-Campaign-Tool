"""Received messages that tie to no request, and the organizer-approved links that tie them (DFGL-04).

`write_run_unmatched` lists every received item whose request is unknown in
run-outputs/RUN/outcomes/unmatched-messages.json (metadata only: message hash, received date,
sender domain, attachment count, up to 3 candidate requests from the ledger register) and queues one
`message_link` decision per message. An approved choice is appended to the link ledger (``links_path``:
project/approvals/message-links.jsonl),
which `received_items` reads on the next run. Nothing is sent, matched by a model or published.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from email import policy
from email.utils import parseaddr
from pathlib import Path

SCHEMA = "records-unmatched-v1"
LINK_SCHEMA = "records-message-link-v1"
LINKS_NAME = "message-links.jsonl"
NO_TIE = frozenset({"unmatched", "not_a_response"})
MAX_CANDIDATES = 3
MAX_ANY_REQUEST = 32  # a ledger with more requests offers no open choice (bounds the exported signing payloads)
MAX_FILE = 8 * 1024 * 1024
HEX64 = re.compile(r"[a-f0-9]{64}")
ID = re.compile(r"[^\x00-\x1f\x7f]{1,200}")


def _need(condition, code):
    if not condition:
        raise ValueError(code)


def _canon(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _regular(path):
    """lstat a private data file: None when absent; ValueError for a symlink or anything not a lone regular file."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    _need(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= MAX_FILE, "message_links_file")
    return info


def _link_rows(raw):
    """-> ({message_sha256: current row}, invalid_line_count) from the raw file bytes. The latest valid line wins; a bad
    line is skipped. A row's ``line_sha256`` is the SHA-256 of its line exactly as stored (no terminating LF, nothing
    else removed or re-serialized); ``supersedes`` is the fingerprint it names, else None. Shared by read_links,
    current_link_rows and append_link so all three pick the same row."""
    rows, invalid = {}, 0
    lines = raw.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    for line in lines:
        try:
            row = json.loads(line)
            ok = (isinstance(row, dict) and row.get("schema") == LINK_SCHEMA and HEX64.fullmatch(str(row.get("message_sha256")))
                  and all(isinstance(row.get(k), str) and ID.fullmatch(row[k]) for k in ("agency_id", "request_id"))
                  and (row.get("supersedes") is None or HEX64.fullmatch(str(row.get("supersedes")))))
        except (ValueError, UnicodeError, RecursionError):
            ok = False
        if not ok:
            invalid += 1
            continue
        rows[row["message_sha256"]] = {"agency_id": row["agency_id"], "request_id": row["request_id"],
                                       "line_sha256": hashlib.sha256(line).hexdigest(), "supersedes": row.get("supersedes"),
                                       "actor": row["actor"] if isinstance(row.get("actor"), str) else None,
                                       "at": row["at"] if isinstance(row.get("at"), str) else None}
    return rows, invalid


def links_path(project):
    """The one message-link ledger: ``<project>/approvals/message-links.jsonl``, beside the approval queue in the directory
    the records user owns. The live project root is root-owned and read-only to that user, so a first tie could never
    create the file there (AGE-2432: the approved tie batch stayed DEFERRED as queue_io). A project that already holds the
    original ``<project>/message-links.jsonl``, or has no approvals directory, keeps the root file; both at once is
    refused, so there is never a second ledger."""
    root = Path(os.path.abspath(project))
    legacy, current = root / LINKS_NAME, root / "approvals" / LINKS_NAME
    _need(not (os.path.lexists(legacy) and os.path.lexists(current)), "message_links_file")
    approvals = root / "approvals"
    return current if approvals.is_dir() and not approvals.is_symlink() and not os.path.lexists(legacy) else legacy


def current_link_rows(project):
    """Read-only current rows (including no-tie sentinels) and invalid-line count; no file means an empty state."""
    path = links_path(project)
    if _regular(path) is None:
        return {}, 0
    return _link_rows(path.read_bytes())


def is_tie(row):
    return row is not None and row["request_id"] not in NO_TIE


def is_model_line(row):
    actor = row.get("actor") if row is not None else None
    return isinstance(actor, str) and actor.startswith("model:")


def link_fingerprints(project):
    """Current link fingerprints and decision metadata, retaining no-tie lines for console history."""
    rows = current_link_rows(project)[0]
    fields = ("agency_id", "request_id", "line_sha256", "actor", "at")
    return {sha: {k: row[k] for k in fields} for sha, row in sorted(rows.items())}


def read_links(project):
    """-> ({message_sha256: (agency_id, request_id)}, invalid_line_count), excluding current no-tie lines."""
    rows, invalid = current_link_rows(project)
    return {sha: (row["agency_id"], row["request_id"]) for sha, row in rows.items() if is_tie(row)}, invalid


def check_relink(current, supersedes, target):
    """The state of a replacement of the line ``supersedes`` by ``target`` (agency_id, request_id) over the message's
    ``current`` row (None when untied): "replay" when the current line already is exactly this replacement, "ok" when
    it may be appended. message_link_stale when the current line is not the replaced one (changed, missing or another
    lineage); message_link_invalid for a malformed fingerprint or a replacement that names the same request."""
    _need(isinstance(supersedes, str) and HEX64.fullmatch(supersedes), "message_link_invalid")
    if current is not None and (current["agency_id"], current["request_id"]) == tuple(target) and current["supersedes"] == supersedes:
        return "replay"
    _need(current is not None and current["line_sha256"] == supersedes, "message_link_stale")
    _need((current["agency_id"], current["request_id"]) != tuple(target), "message_link_invalid")
    return "ok"


def require_current(project, message_sha256, supersedes, target):
    """Read-only precheck of a replacement before its approval is recorded (the writer rechecks atomically)."""
    return check_relink(current_link_rows(project)[0].get(message_sha256), supersedes, target)


def _read_fd(fd):
    chunks, size = [], 0
    while size <= MAX_FILE:
        chunk = os.pread(fd, MAX_FILE + 1 - size, size)
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    _need(size <= MAX_FILE, "message_links_file")
    return b"".join(chunks)


def append_link(project, message_sha256, agency_id, request_id, actor, *, supersedes=None):
    """Append one link line (0600). The same choice is a no-op; a different existing choice is refused unless the line
    is a replacement naming (``supersedes``) the SHA-256 of the exact current line it replaces. The check, the read and
    the append happen under one exclusive lock on the file; no earlier line is ever rewritten."""
    _need(HEX64.fullmatch(message_sha256 or "") and ID.fullmatch(agency_id or "") and ID.fullmatch(request_id or ""),
          "message_link_invalid")
    _need(supersedes is None or (isinstance(supersedes, str) and HEX64.fullmatch(supersedes)), "message_link_invalid")
    path = links_path(project)
    try:  # a replacement never creates the file: with no current line there is nothing to replace
        fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK | (0 if supersedes else os.O_CREAT), 0o600)
    except FileNotFoundError:
        raise ValueError("message_link_stale") from None
    try:
        info = os.fstat(fd)
        _need(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "message_links_file")
        fcntl.flock(fd, fcntl.LOCK_EX)
        raw = _read_fd(fd)
        current = _link_rows(raw)[0].get(message_sha256)
        if supersedes is None:
            _need(current is None or (current["agency_id"], current["request_id"]) == (agency_id, request_id),
                  "message_link_conflict")
            if current is not None:
                return False
        elif check_relink(current, supersedes, (agency_id, request_id)) == "replay":
            return False
        line = {"schema": LINK_SCHEMA, "message_sha256": message_sha256, "request_id": request_id,
                "agency_id": agency_id, "actor": str(actor)[:80], "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        if supersedes is not None:
            line["supersedes"] = supersedes
        data = (b"\n" if raw and not raw.endswith(b"\n") else b"") + (_canon(line) + "\n").encode()
        _need(len(raw) + len(data) <= MAX_FILE, "message_links_file")
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    finally:
        os.close(fd)
    return True


def choose(row, choice):
    """-> (agency_id, request_id) when `choice` is one of the row's candidate request ids, else ValueError. Only when the
    row has no candidate at all and is not a replacement, the choice may instead be one entry of its ``any_request``
    list (an item the engine has no evidence for; the person's signature on the named request is the only trust)."""
    evidence = row.get("evidence") or {}
    candidates = evidence.get("candidates")
    _need(isinstance(candidates, list) and isinstance(choice, str), "message_link_choice")
    if not candidates and evidence.get("supersedes") is None and "any_request" in evidence:
        candidates = evidence["any_request"]
        _need(isinstance(candidates, list), "message_link_choice")
    match = [c for c in candidates if isinstance(c, dict) and c.get("request_id") == choice]
    _need(len(match) == 1 and HEX64.fullmatch(str(row.get("item_id"))), "message_link_choice")
    return match[0]["agency_id"], match[0]["request_id"]


def _mail_header_rows(db, sha):
    """Distinguish no mail, one agreed header row, and competing mail identities (two or more)."""
    if not sha:
        return []
    rows = db.execute("SELECT DISTINCT eml_sha256,headers FROM mail_messages WHERE eml_sha256=? LIMIT 2", (sha,)).fetchall()
    if rows:
        return rows
    return db.execute("SELECT DISTINCT m.eml_sha256,m.headers FROM occurrences o "
                      "JOIN occurrences p ON o.parent_occurrence_id=p.id JOIN mail_messages m ON m.id=p.id "
                      "WHERE o.original_sha256=? LIMIT 2", (sha,)).fetchall()


def _from_address(db, sha):
    """The single From address of an agreed mail row, or None if no single row can be read."""
    rows = _mail_header_rows(db, sha)
    if len(rows) != 1:
        return None
    try:
        fields = json.loads(rows[0][1]).get("fields", [])
        values = [v for k, v in fields if str(k).lower() == "from" and isinstance(v, str)]
        return parseaddr(values[0])[1] if len(values) == 1 else ""
    except (ValueError, TypeError, AttributeError, RecursionError):
        return None


def _sender_domain(db, sha):
    address = _from_address(db, sha)
    if address is None:
        return None
    domain = address.rpartition("@")[2].strip().lower()
    return domain if re.fullmatch(r"[a-z0-9.-]{1,253}", domain) else None


def _sender_mailbox(db, sha):
    """The sender's whole plain-ASCII mail address, lowercased (``name@domain``), else None. Read-only."""
    address = (_from_address(db, sha) or "").strip()
    if not address.isascii():  # checked before lowercasing: some non-ASCII letters lowercase to ASCII
        return None
    address = address.lower()
    return address if re.fullmatch(r"[a-z0-9._%+-]{1,64}@[a-z0-9-]+(?:\.[a-z0-9-]+)+", address) else None


def _subject(eml, headers, *, multipart_projection=False):
    """The single verified Subject from an agreed header row, else None."""
    try:
        data = json.loads(headers)
        if data.get("schema") != "verified-eml-headers-v1" or data.get("source_original_sha256") != eml:
            return None
        if multipart_projection:
            # Older BytesHeaderParser reports a missing MIME body even when the
            # producer deliberately parsed only the header block. Trust no body.
            if data.get("parser_defects") != ["MultipartInvariantViolationDefect"]:
                return None
            types = [v for k, v in data["fields"] if str(k).lower() == "content-type"]
            if len(types) != 1 or not isinstance(types[0], str):
                return None
            content = policy.default.header_factory("Content-Type", types[0])
            if content.defects or content.maintype != "multipart" or not content.params.get("boundary"):
                return None
        elif data.get("parser_defects") != []:
            return None
        values = [v for k, v in data["fields"] if str(k).lower() == "subject"]
    except (ValueError, TypeError, AttributeError, KeyError, RecursionError):
        return None
    return values[0] if len(values) == 1 and isinstance(values[0], str) else None


def _portal_agency(db, domain):
    """Keep the dedicated portal-domain suggestion, never infer identity from a shared portal."""
    owners = _portal_owners(db, domain)
    return owners[0] if len(owners) == 1 else None


def _portal_owners(db, domain):
    """The agencies whose registered portal host is this sender domain (none for a shared platform domain)."""
    from .release_links import PLATFORMS

    if not domain or any(pattern.search(domain) for _, pattern in PLATFORMS):
        return []
    owners = []
    for agency, host in db.execute("SELECT id,portal_host FROM agencies WHERE portal_host IS NOT NULL"):
        host = host.strip().lower() if isinstance(host, str) else ""
        if host and (domain == host or domain.endswith("." + host)):
            owners.append(agency)
    return owners


def _portal_source_agency(db, sha):
    """The one agency whose registered portal host served this original's bytes (a portal download, not mail).

    The fetched host is the agency's own records portal (for example a NextRequest subdomain), so it is matched
    exactly and the shared-platform veto for mail sender domains does not apply. Two portal hosts, or a host held by
    no agency or by several, give no suggestion. It is only a candidate: the organizer still approves the tie.

    The hosts come from the retained portal receipts (occurrences), not the current portal_items version: a newer
    download replaces portal_items.original_sha256 but keeps the old receipt. A receipt whose portal item is missing,
    or a current row with no receipt, means the history is incomplete, so nothing is suggested."""
    if not isinstance(sha, str) or not HEX64.fullmatch(sha):
        return None
    hosts, items = set(), set()
    for (ref,) in db.execute("SELECT source_ref FROM occurrences WHERE kind='portal' AND original_sha256=?", (sha,)):
        row = (db.execute("SELECT portal_host FROM portal_items WHERE id=?", (ref[len("portal-item:"):],)).fetchone()
               if isinstance(ref, str) and ref.startswith("portal-item:") else None)
        if not row or not isinstance(row[0], str) or not row[0].strip():
            return None
        items.add(ref[len("portal-item:"):])
        hosts.add(row[0].strip().lower())
    current = {i for (i,) in db.execute("SELECT id FROM portal_items WHERE original_sha256=?", (sha,))}
    if not current <= items:
        return None
    if len(hosts) != 1:
        return None
    host = hosts.pop()
    owners = [agency for agency, owned in db.execute("SELECT id,portal_host FROM agencies WHERE portal_host IS NOT NULL")
              if isinstance(owned, str) and owned.strip().lower() == host]
    return owners[0] if len(owners) == 1 else None


ORDER = "ORDER BY (r.determination_at IS NOT NULL OR r.production_at IS NOT NULL), r.submitted_at DESC, r.id"


def _references(db, text, where):
    """Registered requests whose external reference appears in ``text`` as a whole token, keyed by request id."""
    found = {}
    for rid, agency, ref in db.execute("SELECT r.id,r.agency_id,r.external_ref FROM requests r " + ORDER).fetchall():
        if (isinstance(ref, str) and 3 <= len(ref) <= 40
                and re.search(r"(?<!\w)" + re.escape(ref) + r"(?!\w)", text, re.IGNORECASE)):
            found.setdefault(rid, {"request_id": rid, "agency_id": agency, "why": "reference %s in the %s" % (ref, where)})
    return found


def _document_text(db, processing, sha):
    """The current extracted text of one original (hash-bound, as received_items reads it), or None if unreadable."""
    from .received_items import _current_units

    factory = db.row_factory
    db.row_factory = sqlite3.Row
    try:
        units, _, _ = _current_units(db, processing, sha, paged=False)
    except (ValueError, OSError):
        return None
    finally:
        db.row_factory = factory
    return "\n".join(u["text"] for u in units) or None


def _portal_evidence(db, sha):
    """Any portal receipt or current portal item for this original, even one that yields no suggestion (a veto)."""
    return db.execute("SELECT 1 FROM occurrences WHERE kind='portal' AND original_sha256=? UNION ALL "
                      "SELECT 1 FROM portal_items WHERE original_sha256=? LIMIT 1", (sha, sha)).fetchone() is not None


def _candidates(db, agency_id, domain, message_sha256=None, *, use_subject=True, text=None):
    """Rank exact Subject references first, then registered requests of the one attributable agency.

    A typed document agency and verified Subject references must agree. With neither, only a dedicated
    portal domain, or for a portal download the agency whose portal host served it, can supply the legacy
    suggestions. A document with no mail and no portal receipt (a local import) can still name its request:
    references in its own extracted ``text`` are offered when they all belong to one agency. No candidate is a
    confirmed tie.
    """
    return _rank(db, agency_id, domain, message_sha256, use_subject=use_subject, text=text)[0]


def _rank(db, agency_id, domain, message_sha256=None, *, use_subject=True, text=None):
    """-> (candidates exactly as `_candidates`, no_evidence). ``no_evidence`` is True only when nothing attributes the
    item at all: no typed agency, no Subject or text reference, no dedicated portal domain and no portal receipt. Every
    veto (competing mail rows or agencies, an ambiguous exact reference, an unattributable portal receipt) is evidence,
    so it is never no_evidence."""
    order = ORDER
    found = {}
    mail = _mail_header_rows(db, message_sha256)
    if len(mail) > 1:
        return [], False  # competing parents or headers are a veto, not missing evidence for fallback
    subject = _subject(*mail[0]) if mail and use_subject else None
    exact_only = False
    if not subject and mail and use_subject and mail[0][0] == message_sha256:
        # Never extend this exception to an attachment through its parent.
        subject = _subject(*mail[0], multipart_projection=True)
        exact_only = bool(subject)
    if subject:
        found = _references(db, subject, "subject")
    owners = {c["agency_id"] for c in found.values()}
    if agency_id:
        owners.add(agency_id)
    if len(owners) > 1:
        return [], False
    if exact_only:
        vetoed = bool(found or owners or _portal_owners(db, domain) or _portal_evidence(db, message_sha256))
        return (list(found.values()) if len(found) == 1 else []), not vetoed
    if owners:
        agency_id = next(iter(owners))
        why = "same agency"
    else:
        agency_id = _portal_agency(db, domain)
        why = "portal domain"
        if not agency_id and not mail:
            agency_id = _portal_source_agency(db, message_sha256)
            why = "downloaded from this agency's records portal"
            if not agency_id and text and not _portal_evidence(db, message_sha256):
                found = _references(db, text, "document text")
                if len({c["agency_id"] for c in found.values()}) == 1:
                    return list(found.values())[:MAX_CANDIDATES], False
                return [], not found
    if not agency_id:
        if _portal_owners(db, domain):  # a sender domain registered to several agencies is a veto, not no evidence
            return [], False
        return [], not _portal_evidence(db, message_sha256)  # a portal receipt is evidence, with or without mail
    rows = db.execute("SELECT r.id,r.agency_id FROM requests r WHERE r.agency_id=? " + order + " LIMIT ?",
                      (agency_id, MAX_CANDIDATES + len(found)))
    for rid, agency in rows:
        found.setdefault(rid, {"request_id": rid, "agency_id": agency, "why": why})
    return list(found.values())[:MAX_CANDIDATES], False


def _any_request(db):
    """Every ledger request as an open choice ({request_id, agency_id}), or [] when the ledger has none, more than
    MAX_ANY_REQUEST, or an id that is not a printable identifier."""
    rows = db.execute("SELECT id,agency_id FROM requests ORDER BY agency_id,id LIMIT ?", (MAX_ANY_REQUEST + 1,)).fetchall()
    if len(rows) > MAX_ANY_REQUEST or not all(isinstance(v, str) and ID.fullmatch(v) for row in rows for v in row):
        return []
    return [{"request_id": rid, "agency_id": agency} for rid, agency in rows]


def _choice_lines(options):
    return ["%d. request %s (agency %s)%s" % (n, c["request_id"], c["agency_id"], " \u2014 " + c["why"] if c.get("why") else "")
            for n, c in enumerate(options, 1)]


def collect(db, received, *, run_id, processing=None):
    """Pure read of the ledger + this run's received items -> records-unmatched-v1 report. With ``processing``, a
    document that has no mail, no portal receipt and no other candidate is also searched for request references in
    its current extracted text (read-only; only the matching request ids are reported). An item with no evidence at all
    (see `_rank`) and no typed agency also carries ``any_request``: every ledger request as an open choice for the
    organizer, kept out of ``candidates`` so no-response reminders are not held for it. An original held only as a
    verified public release to another requester (``public_release`` with ``release_acquired``) answers none of our
    requests, so it is never listed; one whose bytes also arrived by mail is listed as before."""
    entries = []
    seen = set()
    any_request = None
    for item in received["items"]:
        if item.get("request_id") is not None or (item.get("public_release") and item.get("release_acquired")):
            continue
        sha = item["original_sha256"]
        attachments = db.execute(
            "SELECT COUNT(*) FROM occurrences WHERE kind='attachment' AND parent_occurrence_id IN "
            "(SELECT id FROM occurrences WHERE original_sha256=?)", (sha,)).fetchone()[0]
        domain = _sender_domain(db, sha)
        mixed_identity = {"ambiguous_agency_attribution", "typed_join_request_mismatch"}.intersection(
            item.get("diagnostics", ()))
        open_choice = False
        if not mixed_identity:
            candidates, open_choice = _rank(db, item.get("agency_id"), domain, sha)
        else:
            candidates = []
        if not candidates and not mixed_identity and processing is not None and not _mail_header_rows(db, sha):
            text = _document_text(db, processing, sha)
            if text:
                candidates, open_choice = _rank(db, item.get("agency_id"), domain, sha, text=text)
        entry = {"message_sha256": sha, "received_date": (item.get("received_at") or "")[:10] or None,
                 "sender_domain": domain, "attachment_count": attachments, "candidates": candidates,
                 "agency_id": item.get("agency_id")}
        if open_choice and not candidates and not item.get("agency_id"):
            if any_request is None:
                any_request = _any_request(db)
            if any_request:
                entry["any_request"] = any_request
        key = _canon(entry)
        if key not in seen:
            seen.add(key)
            entries.append(entry)
    entries.sort(key=lambda e: e["message_sha256"])
    return {"schema": SCHEMA, "run_id": run_id, "review_required": True, "messages": entries}


def _draft(entry):
    options = entry["candidates"]
    open_options = [] if options else entry.get("any_request") or []
    lines = ["Which request is this message a response to?",
             "Message %s received %s from %s with %d attachment(s). It could not be tied to a request."
             % (entry["message_sha256"][:12], entry["received_date"] or "on an unknown date",
                entry["sender_domain"] or "an unknown sender", entry["attachment_count"])]
    lines += _choice_lines(options)
    if open_options:
        lines.append("Nothing links it to a request. Choose a request only if you know it from the item itself; "
                     "otherwise mark it as not a response.")
    elif not options:
        lines.append("No candidate request was found; you can only mark it as not a response.")
    evidence = {"source": "unmatched", "why": "Message not tied to any request", "candidates": options,
                "limits": ["Your choice becomes a link used from the next run on; nothing is sent."]}
    if open_options:
        evidence["any_request"] = open_options
    return {"item_id": entry["message_sha256"], "agency_id": entry["agency_id"] or "unmatched", "request_id": "unmatched",
            "body": "\n".join(lines), "evidence": evidence}


def _relink_draft(current, supersedes, entry):
    options = [c for c in entry["candidates"] if (c["agency_id"], c["request_id"]) != (current["agency_id"], current["request_id"])]
    lines = ["Is this message tied to the wrong request?",
             "Message %s is currently tied to request %s (agency %s). Approving a different request replaces that tie from the "
             "next run on; the earlier link line and the message's evidence are kept." % (
                 entry["message_sha256"][:12], current["request_id"], current["agency_id"])]
    lines += _choice_lines(options)
    if not options:
        lines.append("No other candidate request was found; you can only leave the tie as it is.")
    return {"item_id": entry["message_sha256"], "agency_id": current["agency_id"], "request_id": "unmatched",
            "body": "\n".join(lines),
            "evidence": {"source": "unmatched", "why": "Message tie marked wrong", "supersedes": supersedes,
                         "replaces": {"agency_id": current["agency_id"], "request_id": current["request_id"]},
                         "candidates": options,
                         "limits": ["Your choice replaces the current tie from the next run on; nothing is sent.",
                                    "Approving does not mean the earlier request never received this message."]}}


def queue_relink(project, run_id, message_sha256, supersedes):
    """Queue (or return) the one ``message_link`` replacement decision for a message whose tie was marked wrong.

    ``supersedes`` is the fingerprint of the message's current link line as the person saw it; a message whose current line
    is not that one is refused with message_link_stale. Candidates come from the run's ledger with the current request left
    out. -> (decision id, created). Nothing is appended to the links file."""
    from ..approval_queue import draft_id, load_queue, queue_message_relink
    from ..draft_templates import MESSAGE_LINK
    from ..run_stages import LedgerBusy
    from ..run_stages import snapshot_ro
    _need(isinstance(run_id, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", run_id) is not None, "unmatched_run_id")
    _need(HEX64.fullmatch(message_sha256 or "") and HEX64.fullmatch(supersedes or ""), "message_link_invalid")
    ident = draft_id(message_sha256, MESSAGE_LINK, supersedes=supersedes)
    existing = next((r for r in load_queue(project) if r["id"] == ident), None)
    if existing is not None:  # a repeated "wrong" never reopens a decision
        return ident, False
    current = current_link_rows(project)[0].get(message_sha256)
    if current is None or current["line_sha256"] != supersedes:
        raise ValueError("message_link_stale")
    try:
        with snapshot_ro(Path(os.path.abspath(project)) / "processing-v1" / "ledger.sqlite") as db:
            # A replacement uses the current agency, but competing mail evidence still vetoes new choices.
            options = _candidates(db, current["agency_id"], None, message_sha256, use_subject=False)
    except LedgerBusy:
        raise ValueError("message_link_ledger_busy") from None
    except sqlite3.Error:
        raise ValueError("message_link_source_missing") from None
    entry = {"message_sha256": message_sha256, "candidates": options}
    return ident, queue_message_relink(project, run_id, _relink_draft(current, supersedes, entry))[1]


WRITER_LOCK_SECONDS = 5.0


@contextlib.contextmanager
def _ledger_writer_lock(processing):
    """The ledger writer lock (``<processing>/run.lock``, the flock records.run.root_lock takes), waiting up to
    WRITER_LOCK_SECONDS for a short writer (an import) to finish; still busy -> RunError("root_locked") and nothing is
    queued (the outputs stage warns). A caller that already holds it in this context is not blocked by itself. The
    file is never created here (the outputs stage leaves the records root unchanged): it is missing only on a root no
    Pipeline ever initialised, which therefore has no writer."""
    from ..run import RunError, require_root_lock
    try:
        require_root_lock(processing)
    except RunError:
        pass
    else:
        yield
        return
    try:
        fd = os.open(processing / "run.lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)  # flock needs no write
    except FileNotFoundError:
        yield
        return
    try:
        deadline = time.monotonic() + WRITER_LOCK_SECONDS
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RunError("root_locked") from None
                time.sleep(0.1)
        yield
    finally:
        os.close(fd)


def write_run_unmatched(project, run_id, include_created=False):
    """Outputs-stage hook, called after write_run_received_items. Writes unmatched-messages.json (0600) and queues
    one `message_link` decision per untied message. Returns the report, or (report, newly queued count) with include_created; raises on any failure (caller warns)."""
    from ..approval_queue import queue_message_links
    from ..run_stages import snapshot_ro
    _need(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", run_id) is not None, "unmatched_run_id")
    project = Path(os.path.abspath(project))
    outcomes = project / "run-outputs" / run_id / "outcomes"
    for part in (project / "run-outputs", project / "run-outputs" / run_id, outcomes):
        _need(part.is_dir() and not part.is_symlink(), "unmatched_unsafe_path")
    source = outcomes / "received-items.json"
    _need(_regular(source) is not None, "unmatched_received_items")
    received = json.loads(source.read_bytes())
    _need(isinstance(received, dict) and received.get("run_id") == run_id and isinstance(received.get("items"), list),
          "unmatched_received_items")
    processing = project / "processing-v1"
    # The ledger writer lock (the one document-import holds while it commits a public-release declaration) is held
    # from the ledger read to the queue append, so no declaration can land between the decision and the write. The
    # release set is read from the CURRENT ledger: a run whose received-items predate a declaration (a stale run or a
    # retry) cannot add a tie for it.
    with _ledger_writer_lock(processing):
        from .received_items import public_release_only
        with snapshot_ro(processing / "ledger.sqlite") as db:
            report = collect(db, received, run_id=run_id, processing=processing)
            released = frozenset(public_release_only(db, processing))
        outcome = queue_message_links(project, run_id, [_draft(e) for e in report["messages"]], released_only=released)
    created, recandidated = outcome["created"], outcome.get("recandidated", 0)
    for entry in report["messages"]:
        del entry["agency_id"]
        entry.pop("any_request", None)  # the report schema is unchanged: open choices live only on the decision
    target, temporary = outcomes / "unmatched-messages.json", outcomes / ".unmatched-messages.json.tmp"
    _need(not target.is_symlink(), "unmatched_unsafe_path")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write((_canon(report) + "\n").encode())
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, target)
    return (report, created, recandidated) if include_created else report
