"""Stage 13. A website referral may need a specific, independently checked answer.

Read only private owner inputs. The inbound supplies a trigger, never a recipient,
letter text, permission, placement, or a finding that records were withheld.
"""
import hashlib
import os

from . import approval_queue as aq, ask_gate, ask_ledger, draft_import
from .outcomes import received_items as ri

SOURCE = "received-items"
SECTION = "received-item-referral"
KIND = "deflection"


def marked(row):
    """A correspondence draft is generally *not* a reply."""
    ev = row.get("evidence")
    return (row.get("kind") == draft_import.KIND and isinstance(ev, dict)
            and ev.get("source") == SOURCE and ev.get("source_section") == SECTION
            and ev.get("reply_kind") == KIND and "followup_kind" not in ev)


def _matches(entry, body):
    raw = body.encode()
    return (entry["body"] == body and entry["sha256"] == hashlib.sha256(raw).hexdigest()
            and type(entry["bytes"]) is int and entry["bytes"] == len(raw))


def _body_bound(row, source):
    """The import digest still names the original. Trace later saves through the same queue history."""
    expected = row["evidence"]["body_sha256"]
    revision = row.get("revision", 0)
    if type(revision) is not int or revision < 0:
        return False
    # A decision consumes one revision even when the text was never edited.
    if revision == 0 or (revision == 1 and row.get("status") == "approved"):
        return hashlib.sha256(row["body"].encode()).hexdigest() == expected
    if source is None or row.get("approval_unverified") or row.get("edit_pending"):
        return False
    history = source.queue_history(row["id"])
    original, current, edits = history["original"], history["current"], history["edits"]
    if (any(history[k] != row[k] for k in ("id", "kind", "revision", "status"))
            or type(history["revision"]) is not int or not isinstance(edits, list) or not edits
            or history["changed"] is not (original["body"] != row["body"]) or original["sha256"] != expected
            or not _matches(original, original["body"]) or not _matches(current, row["body"])):
        return False
    last = 0
    for entry in edits:
        if (type(entry["revision"]) is not int or not last < entry["revision"] <= last + 2
                or not _matches(entry, entry["body"])):
            return False
        last = entry["revision"]
    if type(current["revision"]) is not int or last != current["revision"] or edits[-1]["body"] != row["body"]:
        return False
    if row["status"] == "pending":
        return last == revision and ask_gate.eligible(source.ask_history(), row)
    # Approval consumes a revision. Its verified proof must name the last edited bytes.
    # A subsequent save, including one after a placement, needs a fresh decision.
    if row["status"] != "approved" or revision != last + 1 or not row.get("approved_by"):
        return False
    proof = row["approval_evidence"]
    project = source.pin.source_project_id
    if (type(proof["signed_revision"]) is not int or proof["signed_revision"] != last
            or proof["project"] != project):
        return False
    if "payload_sha256" in proof:
        return proof["payload_sha256"] == hashlib.sha256(aq._project_payload(project, row, last)).hexdigest()
    # For a signed decision the verified queue exports a signature digest instead.
    return set(proof) == {"project", "signed_revision", "signature_sha256"} and bool(
        aq.HEX64.fullmatch(proof["signature_sha256"]))


def bound(row, doc, *, source=None):
    """Verify the original, its current INBOX filing and the cited sources in one received-items outcome."""
    if not isinstance(doc, dict) or not marked(row) or doc.get("schema") != ri.SCHEMA:
        return False
    try:
        ev = row["evidence"]
        sha = ev["source_attachment_sha256"]
        ident = ri.item_id(sha)
        if not (aq.HEX64.fullmatch(sha) and row["item_id"] == ident == ev["reply_item_id"]
                and row["id"] == aq.draft_id(ident, draft_import.KIND)
                and _body_bound(row, source)):
            return False
        item, = [x for x in doc["items"] if x["item_id"] == ident or x["original_sha256"] == sha]
        active, = [x for x in doc["mail_filing"]["inbound"] if x["item_id"] == ident]
        info = item["filing"]
        pair = row["agency_id"], row["request_id"]
        if not (item["item_id"] == ident and item["original_sha256"] == sha
                and (item["agency_id"], item["request_id"]) == pair == (info["agency_id"], info["request_id"])
                and (active["agency_id"], active["request_id"]) == pair and not item.get("message_link_held")
                and info["kind"] == KIND and info["basis"] in ("reviewed", "existing")
                and active["basis"] == info["basis"] and active["received_at"] == info["at"] and info["at"]
                and item["extraction_status"] == "current" and item["mail_basis"]["part"] and item["mail_basis"]["quote"]
                and item["kind"] in ("other", "response") and "error" not in doc["mail_filing"]):
            return False
        originals = [c for c in ev["citations"] if c["source_type"] == "original"]
        inbound = [c for c in ev["citations"] if c.get("original_sha256") == sha
                   and c["source_type"] == "timeline" and c["verification"] == "verified"]
        current = {x["original_sha256"] for x in doc["items"] if x["item_id"] == ri.item_id(x["original_sha256"])}
        return len(inbound) == 1 and all(c["verification"] == "verified" and c["original_sha256"] in current
                                         for c in originals)
    except (*ask_ledger.ERRORS, aq.approval.ApprovalError, IndexError):
        return False


def candidate(source, run_id):
    """Leave the reviewed envelope and authored body intact. The reply identity is the inbound item."""
    draft = draft_import.validate(source)
    ev = draft["evidence"]
    aq._need(draft["kind"] == draft_import.KIND and ev["source_section"] == SECTION
             and "followup_kind" not in ev and ev["envelope"]["thread_item_id"] is None
             and ev["envelope"]["recipient_basis"]["source_type"] == "custodian", "source_invalid")
    ident = ri.item_id(ev["source_attachment_sha256"])
    draft.update(item_id=ident, source_run_id=run_id)
    ev.update(source=SOURCE, reply_kind=KIND, reply_item_id=ident)
    aq._check_draft(**draft)
    return draft


def same_mail(data, row):
    """Bind each cited letter to a unique active receipt and the custodian's reviewed request history."""
    office = ask_ledger.custodian(data, row)
    if office != row["agency_id"]:
        return False
    by_cite = {}
    for (folder, _, uid), sha in data["active"].items():
        by_cite.setdefault(f"{folder}:{uid}", []).append(sha)
    ev = row["evidence"]
    history = {(m["cite"], m["type"]) for m in data["agencies"][office]["messages"]
               if m["request"] == row["request_id"]}
    found = False
    for c in ev["citations"]:
        if c["source_type"] != "timeline":
            continue
        cite, sha = c["source_id"], c.get("original_sha256")
        if by_cite.get(cite) != [sha] or c["verification"] != "verified":
            return False
        direction = "received" if cite.startswith("INBOX:") else "sent"
        if (cite, direction) not in history or not cite.startswith(("INBOX:", "Sent:")):
            return False
        if sha == ev["source_attachment_sha256"] and direction == "received":
            found = True
    return found


def plan(project, doc, run_id):
    """No configured referral inputs is normal. A stale or unreviewed proposal queues nothing."""
    path = ask_ledger.directory(project) / "referral-replies.json"
    if not os.path.lexists(path):
        return {}
    try:
        config = aq._strict_load(ask_ledger.read(path, limit=2 << 20), "source_invalid")
        aq._need(set(config) == {"schema", "inputs"} and config["schema"] == "records-referral-replies-v1"
                 and type(config["inputs"]) is list and len(config["inputs"]) <= 50, "source_invalid")
        wanted = {}
        for source in config["inputs"]:
            draft = candidate(source, run_id)
            key = aq.draft_id(draft["item_id"], draft["kind"])
            aq._need(key not in wanted, "source_conflict")
            wanted[key] = draft
        rows = [dict(draft, id=key, revision=0, status="pending") for key, draft in wanted.items()]
        rows = [r for r in rows if bound(r, doc)]
        if not rows:
            return {}
        data = ask_ledger.load(project, mail=True)
        ask_gate.attach(project, data, rows)
        return {r["id"]: wanted[r["id"]] for r in rows if ask_gate.eligible(data, r) and same_mail(data, r)}
    except aq.ApprovalQueueError:
        raise
    except ask_ledger.ERRORS as error:
        raise aq.ApprovalQueueError("source_invalid") from error
