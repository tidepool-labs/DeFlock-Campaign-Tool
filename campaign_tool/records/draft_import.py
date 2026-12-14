"""Import one operator-checked correspondence or review-copy draft; dry-run by default, never send."""
import argparse
import hashlib
import json
import os
import re
import stat
import sys
from datetime import date
from email.headerregistry import Address

from . import approval_queue as aq, draft_templates

SCHEMA = "records-console-draft-input-v1"
KIND = "correspondence-draft"
# Optional label on an operator-checked correspondence draft that is a no-response or promised-date follow-up.
# Bound into the evidence; placement and the envelope are unchanged. Values match followup_clock's draft kinds.
FOLLOWUP_KINDS = ("reminder-no-response", "reminder-promised-date", "formal-notice-no-response")
MAX_INPUT = 128 * 1024
MAX_TO = 3  # addresses in a list-valued envelope "to" (new letters to a custodian only)
FIELDS = {"schema", "draft_key", "kind", "agency_id", "request_id", "body", "why", "source_run_id",
          "source_attachment_sha256", "source_section", "citations", "envelope"}
SHA = re.compile(r"[a-f0-9]{64}")
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}")
ADDRESS = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?")
NAME_SLOT = re.compile(r"\[(?:your name|name|signature|sign-off|"
                       r"EDIT ME: (?:name|signature|sign-off|requester name and contact))\]", re.IGNORECASE)


def _need(condition, code):
    if not condition:
        raise aq.ApprovalQueueError(code)


def _text(value):
    return isinstance(value, str) and bool(value.strip()) and not any(ord(c) < 32 or ord(c) == 127 for c in value)


def _bounded_text(value, limit):
    if not _text(value):
        return False
    try:
        return len(value.encode("utf-8")) <= limit
    except UnicodeEncodeError:
        return False


def _validate_citations(citations):
    _need(isinstance(citations, list) and len(citations) <= 64, "input_citations")
    required = {"source_type", "source_id", "locator", "as_of", "verification"}
    optional = {"original_sha256", "page", "limits"}
    for citation in citations:
        _need(isinstance(citation, dict) and required <= set(citation)
              and set(citation) <= required | optional, "input_citations")
        _need(citation["source_type"] in ("original", "tracker", "timeline", "public", "missing-original")
              and citation["verification"] in ("verified", "unverified", "missing-original")
              and all(_bounded_text(citation[k], 1024) for k in ("source_id", "locator")), "input_citations")
        as_of = citation["as_of"]
        if as_of is not None:
            _need(isinstance(as_of, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", as_of),
                  "input_citations")
            try:
                date.fromisoformat(as_of)
            except ValueError:
                raise aq.ApprovalQueueError("input_citations") from None
        if "original_sha256" in citation:
            _need(isinstance(citation["original_sha256"], str)
                  and SHA.fullmatch(citation["original_sha256"]), "input_citations")
        if "page" in citation:
            _need(type(citation["page"]) is int and citation["page"] > 0, "input_citations")
        if "limits" in citation:
            _need(citation["limits"] == "" or _bounded_text(citation["limits"], 4000), "input_citations")
        if citation["source_type"] == "original":
            _need("original_sha256" in citation, "input_citations")
        if citation["source_type"] == "missing-original":
            _need(citation["verification"] != "verified" and not {"original_sha256", "page"} & set(citation),
                  "input_citations")


def validate_envelope(envelope):
    """One literal address and subject, with an explicit thread-or-new-recipient basis. A new (unthreaded) letter to
    a custodian may instead name a list of 2..MAX_TO distinct literal addresses (AGE-746: G asked for two); the
    returned envelope then carries them as one To header value, "a@x, b@y"."""
    _need(isinstance(envelope, dict) and set(envelope) == {"to", "subject", "thread_item_id", "recipient_basis"},
          "envelope_invalid")
    to = envelope["to"]
    many = isinstance(to, list)
    addresses = to if many else [to]
    _need(all(_text(a) for a in addresses) and _bounded_text(envelope["subject"], 998), "envelope_invalid")
    basis = envelope["recipient_basis"]
    _need(isinstance(basis, dict) and set(basis) == {"source_type", "source_id", "locator", "checked"},
          "thread_provenance_invalid")
    _need(basis["source_type"] in ("custodian", "source-header") and basis["checked"] is True
          and all(_bounded_text(basis[k], 1024) for k in ("source_id", "locator")), "thread_provenance_invalid")
    _need(not many or (envelope["thread_item_id"] is None and 2 <= len(to) <= MAX_TO
                       and len({a.lower() for a in to}) == len(to)), "recipient_invalid")
    for value in addresses:
        _need(ADDRESS.fullmatch(value) is not None, "recipient_invalid")
        try:
            address = Address(addr_spec=value)
        except ValueError:
            raise aq.ApprovalQueueError("recipient_invalid") from None
        _need(address.addr_spec == value, "recipient_invalid")
    ident = envelope["thread_item_id"]
    if ident is None:
        _need(basis["source_type"] == "custodian", "thread_provenance_invalid")
    else:
        _need(isinstance(ident, str) and SHA.fullmatch(ident) is not None, "thread_provenance_invalid")
        if basis["source_type"] == "source-header":
            _need(basis["source_id"] == ident and basis["locator"] in ("Reply-To", "From"),
                  "thread_provenance_invalid")
    return dict(envelope, to=", ".join(to)) if many else envelope


def identity(doc):
    """Stable section + request + operator draft key, never the body hash."""
    return hashlib.sha256(aq._canon([doc["source_section"], doc["request_id"], doc["draft_key"]]).encode()).hexdigest()


def validate_copy(doc):
    """Review-only provenance: retain caveats verbatim, never infer an original or page."""
    target = doc["target"]
    _need(isinstance(target, dict) and set(target) == {"website", "page", "section"}
          and all(_text(v) for v in target.values()), "input_target")
    if doc["kind"] == "draft-correction-notice":
        correction = doc["correction"]
        _need(isinstance(correction, dict)
              and set(correction) == {"prior_statement", "prior_version", "linkage"}
              and all(_text(v) for v in correction.values()), "input_correction")
    for citation in doc["citations"]:
        _need(isinstance(citation, dict)
              and set(citation) == {"source_type", "source_id", "locator", "as_of", "verification"},
              "input_citations")
        _need(_text(citation["source_type"])
              and citation["verification"] in ("verified", "unverified", "tracker-only", "missing-original"),
              "input_citations")
        for key in ("source_id", "locator", "as_of"):
            value = citation[key]
            _need(_text(value) or (value is None and citation["verification"] != "verified"), "input_citations")


def validate(doc):
    """Validate one v1 instance and return add_draft arguments; no filesystem or network."""
    _need(isinstance(doc, dict), "input_fields")
    kind = doc.get("kind")
    _need(doc.get("schema") == SCHEMA and isinstance(kind, str)
          and kind in (KIND,) + draft_templates.REVIEW_COPY_KINDS, "input_schema")
    copy = kind in draft_templates.REVIEW_COPY_KINDS
    fields = (FIELDS - {"envelope"}) | {"target"} if copy else FIELDS
    if kind == "draft-correction-notice":
        fields = fields | {"correction"}
    if kind == KIND and "followup_kind" in doc:
        _need(doc["followup_kind"] in FOLLOWUP_KINDS, "input_followup_kind")
        fields = fields | {"followup_kind"}
    _need(set(doc) == fields, "input_fields")
    for key in ("draft_key", "agency_id", "request_id", "source_run_id", "source_section"):
        _need(isinstance(doc[key], str) and ID.fullmatch(doc[key]) is not None, "input_" + key)
    _need(isinstance(doc["source_attachment_sha256"], str)
          and SHA.fullmatch(doc["source_attachment_sha256"]) is not None, "input_sha256")
    _need(_text(doc["why"]), "input_why")
    body = doc["body"]
    _need(isinstance(body, str) and bool(body.strip()) and "\x00" not in body, "input_body")
    try:
        data = body.encode("utf-8")
        aq._canon(doc).encode("utf-8")
    except (UnicodeEncodeError, ValueError, TypeError, RecursionError):
        raise aq.ApprovalQueueError("input_utf8") from None
    _need(len(data) <= draft_templates.MAX_BODY_BYTES, "body_bound")
    if copy:
        _need(isinstance(doc["citations"], list) and bool(doc["citations"]), "input_citations")
        validate_copy(doc)
    else:
        _validate_citations(doc["citations"])
        validate_envelope(doc["envelope"])
        # AGE-2087: a letter is signed (with the campaign sign-off); never a name placeholder
        _need(NAME_SLOT.search(body) is None, "input_signoff")
    # Bind original body and run too: the queue compares evidence, not body, on re-import.
    evidence = {k: doc[k] for k in ("schema", "draft_key", "why", "source_run_id", "source_attachment_sha256",
                                   "source_section", "citations")}
    evidence.update({k: doc[k] for k in ("target", "correction") if k in doc} if copy else
                    {k: doc[k] for k in ("envelope", "followup_kind") if k in doc})
    evidence.update(source="terra-import", body_sha256=hashlib.sha256(data).hexdigest())
    draft = {k: doc[k] for k in ("kind", "agency_id", "request_id", "body", "source_run_id")}
    draft.update(item_id=identity(doc), evidence=evidence)
    event = aq._event("draft", aq.draft_id(draft["item_id"], draft["kind"]), 0, aq.PIPELINE_ACTOR, snapshot=draft)
    _need(len(aq._canon(event).encode("utf-8")) <= aq.MAX_EVENT, "input_bound")
    return draft


def read_input(path):
    """Read one capped single-link regular leaf beneath no-follow directory descriptors."""
    parent_fd = leaf_fd = None
    try:
        parent, name = os.path.split(os.path.abspath(path))
        parent_fd = aq._open_chain(parent)
        leaf_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
        info = os.fstat(leaf_fd)
        _need(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= MAX_INPUT,
              "source_invalid")
        raw = aq._read_capped(leaf_fd, MAX_INPUT)
        _need(len(raw) <= MAX_INPUT, "source_invalid")
        return raw
    except (OSError, aq.ApprovalQueueError):
        raise aq.ApprovalQueueError("source_invalid") from None
    finally:
        if leaf_fd is not None:
            os.close(leaf_fd)
        if parent_fd is not None:
            os.close(parent_fd)


def import_draft(project, path, *, apply=False):
    """Read a bounded no-follow regular file. Apply only adds a pending queue row."""
    from . import ask_gate, ask_ledger, mail_drafts, meeting_claims
    doc = aq._strict_load(read_input(path), "input_json")
    draft = validate(doc)
    try:
        if draft["kind"] == KIND:
            mail_drafts.correspondence_envelope(project, draft)  # read-only proof, also on dry-run
    except mail_drafts.MailDraftError as error:
        raise aq.ApprovalQueueError(error.code) from None
    ident = aq.draft_id(draft["item_id"], draft["kind"])
    existing = next((r for r in aq.load_queue(project) if r["id"] == ident), None)
    if existing is not None:
        _need(existing["agency_id"] == draft["agency_id"] and existing["request_id"] == draft["request_id"]
              and aq._canon(existing["evidence"]) == aq._canon(draft["evidence"]), "source_conflict")
    elif draft["kind"] == KIND:
        data = ask_gate.drafting_data(project)
        if data is not None:
            try:
                key = ask_ledger.custodian(data, dict(draft, id=ident))
            except ask_ledger.ERRORS:
                raise aq.ApprovalQueueError("ask_history_incomplete") from None
            _need(not ask_gate.gaps(data, key), "ask_history_incomplete")
            # Never queue a letter naming another vendor's system than this office's records show.
            _need(not ask_gate.camera_vendor.misnamed(data["strategy"], key, draft["body"]), "vendor_mismatch")
            if not data["agencies"][key]["messages"]:
                try:
                    contact = ask_gate.first_contact(data, key, draft)
                    _need(not contact["problems"], "first_contact_required")
                except ValueError:
                    raise aq.ApprovalQueueError("first_contact_required") from None
            try:
                claims = meeting_claims.references(data["strategy"], key, draft)
                numbers = {i["number"] for i in ask_ledger.numbered(draft["body"])} or {"letter"}
                _need(set(claims) == numbers, "meeting_claim_required")
            except ValueError:
                raise aq.ApprovalQueueError("meeting_claim_required") from None
    row = aq.add_draft(project, **draft) if apply else existing
    return {"id": ident, "action": "existing" if existing else "queued" if apply else "would_queue",
            "status": row["status"] if row else "pending", "applied": apply}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="records draft-import", description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--file", required=True)
    parser.add_argument("--apply", action="store_true", help="queue only; never approve, place or send")
    args = parser.parse_args(argv)
    try:
        result = import_draft(args.project, args.file, apply=args.apply)
    except aq.ApprovalQueueError as error:
        print("draft-import: " + error.code, file=sys.stderr)
        return 3 if error.code == "source_conflict" else 2
    except (OSError, ValueError):
        print("draft-import: input_invalid", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
