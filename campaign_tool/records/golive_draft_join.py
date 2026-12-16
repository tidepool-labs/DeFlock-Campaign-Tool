"""Go-live reply-draft join (DFS1123-2312-13): is this exact (queue id, revision) a real reply draft in ONE sealed export?

``python -m campaign_tool.records.golive_draft_join --export-root DIR --name EXPORT --queue-id ID --revision N
[--max-age-hours H] [--json]`` verifies the named export with ``Pinner.historical_sealed``, which returns the Pin AND the
manifest bytes from the one manifest read that was verified, and prints those bytes' SHA-256 with every result, so a
freshness check and a signoff cite the same manifest (its ``exported_at`` is parsed from those same bytes). The queue and
mail-draft bytes parsed for the join are hashed against that same manifest, so a file swapped only while being read is refused.
A nonzero placement
count is not provenance and a link in the review page does not name a reply: the pair must be a queue row of a reply
kind AND have a mail-draft row in the Drafts mailbox (placed / found_existing) in that same export.
A reviewed referral reply must additionally bind to the actual inbound in that export's received-items file.

Read-only on the export; it never opens the live project or the mailbox and prints no draft text, address or subject,
only ids, kind, state and digests. A PASS is machine-valid evidence for a reviewer, not a semantic acceptance.

``--evidence-row`` prints, instead of the result, a JSON array with ONE stage-13 ``records-golive-evidence-v1`` live
row whose source is the cited manifest (``EXPORT.json`` and the same SHA-256): a pass only when the join passed, else a
fail with the join's code. Save it to a file and record it with ``golive_record live``. An unverified export prints no
row (exit 2).
"""
import argparse
import hashlib
import json
import math
import re
import sys
import time
from datetime import datetime, timezone

from . import approval_queue as aq, console_export as ce, console_snapshot as cs, draft_templates, golive_record, mail_drafts

STAGE = "13"
REPLY_KINDS = ("reply-extension", "appeal-denial", "fee-reply")
IN_MAILBOX = ("placed", "found_existing")
DEFAULT_MAX_AGE_HOURS = 36.0
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}")
STAMP = "%Y-%m-%dT%H:%M:%SZ"
UNVERIFIED = (cs.SnapshotError, ce.ExportError, aq.ApprovalQueueError, mail_drafts.MailDraftError, OSError, ValueError,
              KeyError, TypeError, AttributeError)
# The only reasons ever printed for EXPORT_UNVERIFIED. An error's own text can come from the export (an unavailable model
# file carries its own ``code`` string), so anything outside this fixed vocabulary is reported as REASON_OTHER.
REASONS = frozenset((
    "console_model_invalid", "console_model_mismatch", "console_model_missing", "export_changed", "export_hash_mismatch",
    "export_manifest_invalid", "export_missing", "export_name_invalid", "export_not_regular", "export_oversize",
    "export_root_unsafe", "export_rows_invalid", "export_time_invalid", "export_unreadable", "export_unsafe"))
REASON_OTHER = "export_unavailable"


def safe_reason(code):
    """``code`` if it is one of the fixed REASONS, else REASON_OTHER: export-supplied text is never echoed."""
    return code if isinstance(code, str) and code in REASONS else REASON_OTHER


class Unverified(Exception):
    def __init__(self, code):
        code = safe_reason(code)
        super().__init__(code)
        self.code = code


def _sealed_files(raw):
    """The manifest's ``files`` map (relative path -> sha256) from the exact manifest bytes this run cites."""
    files = aq._strict_load(raw, "export_manifest_invalid").get("files")
    if not (isinstance(files, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in files.items())):
        raise Unverified("export_manifest_invalid")
    return files


def _rows(rows, id_key):
    ok = isinstance(rows, list) and all(
        isinstance(r, dict) and isinstance(r.get(id_key), str) and type(r.get("revision")) is int for r in rows)
    if not ok:
        raise Unverified("export_rows_invalid")
    return rows


def _exported_at(pin):
    try:
        return datetime.strptime(pin.exported_at, STAMP).replace(tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        raise Unverified("export_time_invalid") from None


def _word(value, allowed):
    """A controlled-vocabulary value for output; anything else is shown as ``unknown`` (never exported text)."""
    return value if value in allowed else "unknown"


def _decide(queue, drafts, queue_id, revision, *, received=None, source=None):
    """(code or None, kind, state) from the exported queue rows and mail-draft rows for one exact pair."""
    same_id = [r for r in queue if r["id"] == queue_id]
    exact = [r for r in same_id if r["revision"] == revision]
    if not same_id:
        return "REPLY_ROW_MISSING", None, None
    if not exact:  # the id exists only at another revision: this one is superseded (or not reached)
        return "REPLY_REVISION_MISMATCH", None, None
    kind = exact[0].get("kind")
    from . import referral_replies
    referral = received is not None and referral_replies.bound(exact[0], received, source=source)
    if kind not in REPLY_KINDS and not referral:
        return "REPLY_NOT_REPLY_KIND", kind, None
    mine = [d for d in drafts if d["queue_id"] == queue_id]
    placed = [d for d in mine if d["revision"] == revision]
    if not placed:
        # a placement of another revision never counts for this one
        return ("REPLY_REVISION_MISMATCH" if mine else "REPLY_NOT_PLACED"), kind, None
    state = placed[0].get("state")
    if (state not in IN_MAILBOX or
            (referral and (exact[0].get("status") != "approved" or exact[0].get("approval_unverified")))):
        return "REPLY_NOT_PLACED", kind, state
    return None, kind, state


def check(export_root, name, queue_id, revision, max_age_hours=DEFAULT_MAX_AGE_HOURS, now=None):
    """The result dict for one export; ``code`` is None on PASS. Raises Unverified for a bad export."""
    now = time.time() if now is None else now
    try:
        pin, raw = cs.Pinner(export_root).historical_sealed(name)  # the Pin and the bytes it verified: one manifest read
        source = cs.SnapshotSource(pin, expected=_sealed_files(raw))  # parsed bytes must hash to the cited manifest
        queue = _rows(source.queue_rows(), "id")
        drafts = _rows(source.mail_drafts(), "queue_id")
        from . import referral_replies
        from .outcomes import received_items as ri
        received = None
        if any(r["id"] == queue_id and r["revision"] == revision and referral_replies.marked(r) for r in queue):
            received = source.outcome("received-items.json", ri.SCHEMA, ri.MAX_OUTPUT_BYTES)
        # The queue is current by id; the placement projection is current by (id, revision).
        # Never choose a winner by row order if either projection is ambiguous.
        if len({r["id"] for r in queue}) != len(queue) or len({(d["queue_id"], d["revision"]) for d in drafts}) != len(drafts):
            raise Unverified("export_rows_invalid")
        decision = _decide(queue, drafts, queue_id, revision, received=received, source=source)
        if cs.Pinner(export_root).historical_sealed(name) != (pin, raw):  # a swap or edit after we read is refused
            raise Unverified("export_changed")
        taken = _exported_at(pin)
    except UNVERIFIED as error:
        code = getattr(error, "code", None) or (str(error) if isinstance(error, ce.ExportError) else "export_unreadable")
        raise Unverified(code) from None
    result = {"export": pin.name, "run_id": pin.run_id, "exported_at": pin.exported_at,
              "manifest_sha256": hashlib.sha256(raw).hexdigest(), "queue_id": queue_id, "revision": revision,
              "kind": None, "state": None, "code": None}
    if taken > now:
        result["code"] = "EXPORT_FUTURE"
    elif now - taken > max_age_hours * 3600:
        result["code"] = "EXPORT_STALE"
    else:
        code, kind, state = decision
        result.update(code=code, kind=_word(kind, draft_templates.KINDS), state=_word(state, mail_drafts.STATES))
    return result


def render(result, as_json):
    if as_json:
        return json.dumps(result, sort_keys=True)
    fields = " ".join("%s=%s" % (k, result[k]) for k in ("queue_id", "revision", "kind", "state", "export", "exported_at",
                                                         "manifest_sha256") if result.get(k) is not None)
    return ("PASS " if result["code"] is None else result["code"] + " ") + fields


def evidence_row(result, now=None):
    """The one stage-13 live row for this result, bound to the manifest digest the result cites."""
    now = datetime.now(timezone.utc) if now is None else now
    return golive_record.live_row(STAGE, result["code"], ce.SCHEMA, result["manifest_sha256"], ce.MANIFEST, now)


def _args(argv):
    parser = argparse.ArgumentParser(prog="golive_draft_join", description="Confirm one reply draft by queue id and revision in one pinned export.")
    parser.add_argument("--export-root", required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--queue-id", required=True)
    parser.add_argument("--revision", required=True, type=int)
    parser.add_argument("--max-age-hours", type=float, default=DEFAULT_MAX_AGE_HOURS)
    out = parser.add_mutually_exclusive_group()
    out.add_argument("--json", action="store_true")
    out.add_argument("--evidence-row", action="store_true", help="print one stage-13 live evidence row (JSON array)")
    args = parser.parse_args(argv)
    if not ID.fullmatch(args.queue_id) or args.revision < 0 or not args.max_age_hours > 0:
        parser.error("queue id, revision or max age out of range")
    if args.evidence_row and not (math.isfinite(args.max_age_hours) and args.max_age_hours <= DEFAULT_MAX_AGE_HOURS):
        # Live evidence keeps the policy age limit; a wider limit stays diagnostic output only.
        parser.error(f"--evidence-row needs --max-age-hours of at most {DEFAULT_MAX_AGE_HOURS:g}")
    return args


def main(argv=None):
    args = _args(sys.argv[1:] if argv is None else argv)
    try:
        result = check(args.export_root, args.name, args.queue_id, args.revision, args.max_age_hours)
    except Unverified as error:
        reason = safe_reason(error.code)
        print(json.dumps({"code": "EXPORT_UNVERIFIED", "reason": reason}, sort_keys=True) if args.json
              else "EXPORT_UNVERIFIED reason=" + reason)
        return 2
    print(json.dumps([evidence_row(result)], sort_keys=True) if args.evidence_row else render(result, args.json))
    return 0 if result["code"] is None else 1


if __name__ == "__main__":
    sys.exit(main())
