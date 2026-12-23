"""records e2e-proof: replay ONE stored incoming message through every stage and write a proof report (REC-AUTO-11).

The message (an .eml already in a local mail store, attachments included) is copied into a fresh sandbox project
under ``--out``; the live project, mailbox and ledger are never opened for writing. Nothing is fetched, sent,
posted or published, and no credential or environment file is read. The stages run in order and each is timed:

  arrival_trigger -> [adoption_setup -> delta -> adoption, with --with-adoption] -> save_mail -> extract ->
  digest_gates -> outputs (inventory, classify, policy comparison,
  gap proposals, follow-up drafts, next steps) -> next_steps check -> telegram_text (a file, never sent) ->
  console pages (each must show this replay's own message, documents, step states, findings, stated dates and drafts)
  -> deny one next step through the real panel POST (writes the decision to the queue journal and sends nothing).

The report lists every stage's output file, every manual step the run needed (there should be none) and the originals
extract did not read (``unread``: hash prefix, kind, outcome code). Output is
metadata only: counts, codes, relative file names. The pages and queue hold the private record text, so the sandbox
stays private on this host and is never to be committed.
"""
import argparse
import contextlib
import csv
import hashlib
import http.client
import io
import json
import os
import re
import sqlite3
import stat
import sys
import tempfile
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

from . import approval_queue, arrival, arrival_summary, console_apply, console_journal, console_layout, draft_templates, followup_clock, followup_route
from . import native_extract, notify_text, run_orchestrator, run_stages
from .outcomes import gap_proposals, received_items
from .outcomes.reading import esc

SCHEMA = "records-e2e-proof-v1"
MARKER = run_stages.SANDBOX_MARKER
# The page asked for each kind of item even when the replay has none of it; _items says what must stand on which page.
PAGES = {"inbox": "/documents", "documents": "/documents", "run_health": "/runs", "findings": "/documents",
         "deadlines": "/documents", "drafts": "/drafts", "next_steps": "/next-steps"}
NEXT_KINDS = ("next-social-post", "next-site-update", "next-followup-probe")
ARRIVAL_DONE = ("sync", "delta", "adoption", "portal")  # the live mailbox-side stages; a replay starts after them
# Extract outcomes that leave an original unread because of THIS host/pipeline (a missing parser, decoder or
# workbook policy, an OCR wait, a timeout or error): each is a manual step. CORRUPT_DOCUMENT and EXTRACT_INCOMPLETE are
# agency-side (the supplied bytes are damaged or partial): they are listed as unread but do not fail the proof.
EXTRACT_UNFINISHED = ("AWAITING_OCR", "EXTRACT_ERROR", "EXTRACT_TIMEOUT", "EXTRACT_NOT_ACCEPTED",
                      "PARSER_MISSING", "DECODER_NEEDED", "WORKBOOK_POLICY_REQUIRED")
AGENCY_SIDE = ("CORRUPT_DOCUMENT", "EXTRACT_INCOMPLETE")
EXTRACT_LIST_UNAVAILABLE = "extract:PROOF_EXTRACT_LIST_UNAVAILABLE"
EXTRACT_LIST_SCHEMA = "records-extract-outcomes-v1"
EXTRACT_LIST_MAX_BYTES = 16 * 1024 * 1024
SHA256 = re.compile(r"^[0-9a-f]{64}$")
FORM = re.compile(r"^[A-Za-z0-9_.+-]{1,32}$")
SEED_SCHEMA = "records-e2e-seed-v1"
SEED_MAX_BYTES = 64 * 1024
# Optional seed block {asked, autonomy, source_sha256}: proves which owner queued the follow-up for a seeded reply.
FOLLOWUP_ASKED_MAX = 16 * 1024
TRACKER_NAME = "MASTER-REQUEST-TRACKER.csv"
FOLLOWUP_FAILURES = ("FOLLOWUP_DRAFT_MISSING", "FOLLOWUP_DRAFT_COUNT_INVALID", "FOLLOWUP_PROOF_UNAVAILABLE")
FOLLOWUP_OWNERS = ("received_items", "engine", "followup_clock", "manual", "none")
FOLLOWUP_STATUSES = ("queued", "drafting_off", "manual", "no_route", "missing_draft")
RECEIVED_DRAFT_KINDS = ("fee-reply", "appeal-denial", "reply-extension")
DRAFTING_OFF = "route found, drafting off"
OUTPUTS_UNFINISHED = re.compile(r"^(OUTPUTS_[A-Z_]+_UNAVAILABLE|OUTPUTS_DIGEST_UNRESOLVED)$")
# --with-adoption: fixed fictional identity of the synthetic export (never read from a message, setting or mailbox)
ADOPTION_ACCOUNT, ADOPTION_FOLDER = "owner@adoption.example.invalid", "Sandbox.example.invalid/INBOX"
ADOPTION_CONFIG, ADOPTION_CONFIG_SCHEMA = ".e2e-adoption-config.json", "mail-history-adoption-v1"
ADOPTION_STAGES = ("delta", "adoption")  # actually run (not skipped) when the rehearsal is on


class ProofError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _run_id(now):
    return "run_%s_%s" % (now.strftime("%Y%m%dT%H%M%SZ"), os.urandom(4).hex())


def pick_message(message, mail_store, nth):
    """The .eml to replay: ``message``, or the Nth newest .eml (1 = newest) under ``mail_store``."""
    if message:
        path = Path(message)
    else:
        if not mail_store:
            raise ProofError("MESSAGE_REQUIRED")
        found = sorted((p for p in Path(mail_store).rglob("*.eml") if p.is_file() and not p.is_symlink()),
                       key=lambda p: (p.stat().st_mtime_ns, str(p)), reverse=True)
        if not 1 <= nth <= len(found):
            raise ProofError("MESSAGE_NOT_FOUND")
        path = found[nth - 1]
    if path.suffix != ".eml" or not path.is_file() or path.is_symlink():
        raise ProofError("MESSAGE_NOT_FOUND")
    return path


class Timeline:
    def __init__(self, root):
        self.root, self.stages, self.failed = root, [], False

    def run(self, name, function, outputs=()):
        """Run one stage; an earlier failure marks the rest ``not_run``. Exception text is never kept."""
        entry = {"stage": name, "status": "not_run", "seconds": 0.0, "code": "EARLIER_STAGE_FAILED",
                 "detail": {}, "outputs": []}
        self.stages.append(entry)
        if self.failed:
            return entry
        started = time.monotonic()
        try:
            status, code, detail = function()
        except ProofError as error:
            status, code, detail = "fail", error.code, {}
        except Exception as error:  # noqa: BLE001 - content-free: only the exception class name is kept
            status, code, detail = "fail", "STAGE_" + type(error).__name__.upper(), {}
        entry.update(status=status, code=code, detail=detail, seconds=round(time.monotonic() - started, 3))
        entry["outputs"] = sorted(str(p.relative_to(self.root)) for p in (self.root / o for o in outputs)
                                  if p.exists())
        self.failed = status == "fail"
        return entry


def _stage(argv):
    """Run one run_stages adapter in-process; return (exit_code, parsed result line)."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = run_stages.main(argv)
    lines = out.getvalue().strip().splitlines()
    if len(lines) != 1:
        raise ProofError("STAGE_OUTPUT_INVALID")
    return code, json.loads(lines[0])


# One scanned page costs a pdftoppm child plus a tesseract child, each allowed OCR_PAGE_TIMEOUT. The default 120 s stage
# leaves a ~100 s document budget, which cut the page after its OCR finished (EXTRACT_TIMEOUT). With --ocr the extract
# stage gets 600 s and a document budget of 2 * page timeout + 60 s, which stays under stage timeout - DEADLINE_MARGIN.
STAGE_TIMEOUT, OCR_STAGE_TIMEOUT, OCR_PAGE_TIMEOUT = 120, 600, 120
OCR_DOCUMENT_TIMEOUT = 2 * OCR_PAGE_TIMEOUT + 60


def _adapter(name, project, run_id, *extra):
    timeout = [] if "--timeout" in extra else ["--timeout", str(STAGE_TIMEOUT)]
    code, line = _stage([name, "--project", str(project), *timeout, "--run-id", run_id,
                         "--require-sandbox", *extra])
    detail = {"counts": line.get("counts"), "outcomes": line.get("outcomes", [])}
    if code != 0 or line.get("status") == "fail":
        return "fail", line.get("error_code") or "STAGE_FAILED", detail
    return line["status"], line.get("error_code"), detail


def _get(port, path):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    try:
        conn.request("GET", path, headers={"Host": "127.0.0.1:%d" % port})
        response = conn.getresponse()
        return response.status, response.read().decode("utf-8", "replace")
    finally:
        conn.close()


def _post(port, path, fields):
    body = urlencode(fields)
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    try:
        conn.request("POST", path, body=body, headers={
            "Host": "127.0.0.1:%d" % port, "Origin": "http://127.0.0.1:%d" % port,
            "Content-Type": "application/x-www-form-urlencoded", "Content-Length": str(len(body))})
        response = conn.getresponse()
        response.read()
        return response.status
    finally:
        conn.close()


def _seed_rows(seed):
    """Read the sandbox seed; accept either one legacy join target or explicit attachment targets."""
    try:
        path = Path(seed)
        if path.is_symlink() or not path.is_file() or path.stat().st_size > SEED_MAX_BYTES:
            raise ValueError
        doc = json.loads(path.read_bytes())
        text = lambda v: type(v) is str and bool(v.strip())  # noqa: E731
        agencies, requests = doc["agencies"], doc["requests"]
        facts = doc.get("fact_sheets")
        if (type(doc) is not dict or doc.get("schema") != SEED_SCHEMA or type(agencies) is not list
                or type(requests) is not list or not agencies or not requests
                or not (facts is None or type(facts) is dict)):
            raise ValueError
        rows = [(a["id"], a["name"], a.get("jurisdiction")) for a in agencies]
        reqs = [(r["id"], r["agency_id"], r.get("external_ref"), r.get("submitted_at"), r["status"]) for r in requests]
        ids, rids = {a[0] for a in rows}, {r[0] for r in reqs}
        owner = {r[0]: r[1] for r in reqs}
        if (len(ids) != len(rows) or len(rids) != len(reqs) or not all(text(v) for r in rows for v in r[:2])
                or not all(text(r[0]) and text(r[1]) and text(r[4]) for r in reqs)
                or any(r[1] not in ids for r in reqs)):
            raise ValueError
        followup = _followup_block(doc.get("followup"))
        explicit = "document_joins" in doc
        joins = doc["document_joins"] if explicit else [doc["join"]]
        if (type(joins) is not list or not joins or
                (explicit and ("join" in doc or followup is not None))):
            raise ValueError
        fields = {"agency_id", "request_id"} | ({"document_sha256"} if explicit else set())
        targets = {}
        for join in joins:
            if type(join) is not dict or set(join) != fields:
                raise ValueError
            agency, request = join["agency_id"], join["request_id"]
            digest = join.get("document_sha256")
            if (not text(agency) or not text(request) or owner.get(request) != agency or digest in targets
                    or (explicit and (type(digest) is not str or not SHA256.fullmatch(digest)))):
                raise ValueError
            targets[digest] = (agency, request)
        return rows, reqs, targets, facts, followup
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise ProofError("SEED_INVALID") from None


def _followup_block(block):
    """Validated optional ``followup`` seed block ``{asked, autonomy, source_sha256}`` or None when absent."""
    if block is None:
        return None
    if (type(block) is not dict or set(block) != {"asked", "autonomy", "source_sha256"}
            or type(block["asked"]) is not str or not block["asked"].strip() or "\0" in block["asked"]
            or len(block["asked"].encode("utf-8")) > FOLLOWUP_ASKED_MAX or block["autonomy"] not in ("off", "draft")
            or type(block["source_sha256"]) is not str or not SHA256.match(block["source_sha256"])):
        raise ValueError
    return dict(block)


def _seed_file(path, data):
    """New 0600 file inside the replay sandbox; an existing path is refused, never replaced."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
    except OSError:
        raise ProofError("SEED_SETUP_REFUSED") from None


def _followup_files(agency_id, request_id, external_ref, followup):
    """(tracker csv bytes, followup-settings bytes) for the seeded request; only the target agency may draft."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["agency_id", "request_id", "what was asked"])
    writer.writerow([agency_id, external_ref or request_id, followup["asked"]])
    settings = {"schema": followup_clock.SETTINGS_SCHEMA, "default": {"autonomy": "off"},
                "agencies": {agency_id: {"autonomy": followup["autonomy"]}}}
    return out.getvalue().encode("utf-8"), (json.dumps(settings, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _apply_seed(project, seed, state=None):
    """Write sandbox-only agencies, requests, typed joins and optional comparison inputs.

    Explicit document targets must cover exactly the saved attachments and do not join the envelope.
    Legacy seeds keep their original behavior, including the optional one-attachment follow-up fixture.
    """
    project = Path(project)
    marker = project / MARKER
    if (project.is_symlink() or project.name != "project" or marker.is_symlink() or not marker.is_file()
            or marker.read_text(encoding="utf-8") != "e2e-proof sandbox\n"):
        raise ProofError("SEED_NOT_SANDBOX")
    agencies, requests, targets, facts, followup = _seed_rows(seed)
    tracker_path, settings_path = project / TRACKER_NAME, project / followup_clock.SETTINGS_FILE
    if followup and (os.path.lexists(tracker_path) or os.path.lexists(settings_path)):
        raise ProofError("SEED_SETUP_REFUSED")
    db = sqlite3.connect(str(project / "processing-v1" / "ledger.sqlite"), isolation_level=None)
    try:
        db.execute("BEGIN IMMEDIATE")
        originals = [r[0] for r in db.execute("SELECT sha256 FROM originals ORDER BY sha256")]
        message = [r[0] for r in db.execute("SELECT eml_sha256 FROM mail_messages")]
        if len(message) != 1 or not originals:
            raise ProofError("SEED_NO_MESSAGE")
        explicit = None not in targets
        if explicit:
            if set(originals) - {message[0]} != targets.keys():
                raise ProofError("SEED_DOCUMENT_SET_MISMATCH")
            originals = sorted(targets)
        if followup:
            if followup["source_sha256"] == message[0] or followup["source_sha256"] not in originals:
                raise ProofError("SEED_FOLLOWUP_SOURCE_INVALID")
            originals = [followup["source_sha256"]]
        db.executemany("INSERT INTO agencies(id, name, jurisdiction) VALUES(?,?,?)", agencies)
        db.executemany("INSERT INTO requests(id, agency_id, external_ref, submitted_at, status) VALUES(?,?,?,?,?)", requests)
        evidence = json.dumps({"locator": "e2e-proof seed", "source_sha256": message[0]}, sort_keys=True,
                              separators=(",", ":"))
        db.executemany("INSERT INTO joins(id, original_sha256, agency_id, request_id, join_type, evidence, status) "
                       "VALUES(?,?,?,?,'e2e_proof_seed',?,'typed')",
                       [(hashlib.sha256(b"e2e-seed\0" + o.encode()).hexdigest(), o,
                         *targets[o if explicit else None], evidence) for o in originals])
        db.execute("COMMIT")
    except sqlite3.Error:
        raise ProofError("SEED_LEDGER_REFUSED") from None
    finally:
        db.close()
    if followup:
        agency_id, request_id = targets[None]
        external_ref = next(r[2] for r in requests if r[0] == request_id)
        tracker, settings = _followup_files(agency_id, request_id, external_ref, followup)
        _seed_file(tracker_path, tracker)
        _seed_file(settings_path, settings)
        if state is not None:
            state["followup"] = {"agency_id": agency_id, "request_id": external_ref or request_id,
                                 "autonomy": followup["autonomy"]}
    if facts is not None:
        tmp = project / ".agency-fact-sheets.json.tmp"
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(facts, indent=2) + "\n")
        os.replace(tmp, project / "agency-fact-sheets.json")
    return "ok", None, {"agencies": len(agencies), "requests": len(requests), "joins": len(originals),
                        "fact_sheets": int(facts is not None)}


def _adoption_guard(project):
    """Sandbox-only gate for the adoption rehearsal: ``ADOPTION_NOT_SANDBOX`` unless PROJECT is the replay's own
    ``project`` directory (no symlink) holding an owner-only regular marker with the exact sandbox text."""
    project = Path(project)
    marker = project / MARKER
    try:
        root_info, info = os.lstat(project), os.lstat(marker)
        ok = (project.name == "project" and stat.S_ISDIR(root_info.st_mode) and stat.S_ISREG(info.st_mode)
              and info.st_uid == os.geteuid() and not info.st_mode & 0o077
              and run_stages.sandbox_refusal(str(project)) is None
              and marker.read_text(encoding="utf-8") == "e2e-proof sandbox\n")
    except (OSError, ValueError):
        ok = False
    if not ok:
        raise ProofError("ADOPTION_NOT_SANDBOX")


def _private_dir(path):
    """Create ``path`` (0700) or accept an existing owner-only real directory; anything else is refused."""
    try:
        if not os.path.lexists(path):
            os.mkdir(path, 0o700)
        info = os.lstat(path)
    except OSError:
        raise ProofError("ADOPTION_SETUP_REFUSED") from None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ProofError("ADOPTION_SETUP_REFUSED")


def _private_file(path, data):
    """Write ``data`` as a new 0600 file, or accept an existing regular owner-only file with identical bytes."""
    try:
        if os.path.lexists(path):
            info = os.lstat(path)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077
                    or Path(path).read_bytes() != data):
                raise ProofError("ADOPTION_SETUP_REFUSED")
            return
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
    except OSError:
        raise ProofError("ADOPTION_SETUP_REFUSED") from None


def _adoption_config_bytes():
    """The owner-only mail-history-adoption-v1 config for the fresh sandbox (no marker pin: there is no marker)."""
    return (json.dumps({"schema": ADOPTION_CONFIG_SCHEMA, "source": "mail-history", "adoption": "enabled",
                        "disable_marker_sha256": None}, sort_keys=True) + "\n").encode()


def _mime_payload(raw, locator):
    """Decoded payload of the MIME part at ``locator`` ("1.2.1") of ``raw``, as the real exporter reads it."""
    from email import policy
    from email.parser import BytesParser
    part = BytesParser(policy=policy.default).parsebytes(raw)
    for index in locator.split(".")[1:]:
        part = list(part.iter_parts())[int(index) - 1]
    return part.get_payload(decode=True) or b""


def _adoption_receipt(raw, now):
    """(receipt dict, {relative object path: bytes}) for ``raw``, laid out as the real exporter does: the exact EML
    plus one object per attachable MIME part, listed by the real ``mail_delta`` classification. A message the real
    classifier rejects gets no part list, so the real delta/adoption adapter refuses it with its own code."""
    from .intake import mail_delta
    sha = hashlib.sha256(raw).hexdigest()
    where = lambda digest: "objects/%s/%s" % (digest[:2], digest)  # noqa: E731
    objects = {where(sha): raw}
    try:
        candidates = [c for c in mail_delta.mime_candidates(None, raw=raw, legacy_scalar=True) if c["attachable"]]
    except mail_delta.Rejected:
        candidates = []
    attachments = []
    for candidate in candidates:
        payload = _mime_payload(raw, candidate["locator"])
        if hashlib.sha256(payload).hexdigest() != candidate["sha"]:
            raise ProofError("ADOPTION_SETUP_REFUSED")
        objects[where(candidate["sha"])] = payload
        attachments.append({"part": candidate["locator"], "path": where(candidate["sha"]), "bytes": candidate["size"],
                            "sha256": candidate["sha"], "filename": mail_delta.safe_filename(candidate["name"]),
                            "original_filename": candidate["name"], "content_type": candidate["content_type"]})
    receipt = {"complete": True, "account_id": ADOPTION_ACCOUNT, "folder": ADOPTION_FOLDER, "uidvalidity": 1, "uid": 1,
               "bytes": len(raw), "internaldate": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
               "original_eml": {"path": where(sha), "bytes": len(raw), "sha256": sha}, "attachments": attachments}
    return receipt, objects


def _prepare_adoption(project, raw, now):
    """Sandbox-only: write a synthetic owner adoption config and a synthetic mail-store export of ``raw`` under the
    replay's own project, and initialise its empty canonical ledger. The account and folder are fixed fictional
    ``.example.invalid`` values, never read from the message or from any real mailbox or setting. Existing generated
    material is reused only when byte-identical; anything else is refused without being changed."""
    project = Path(os.path.abspath(project))
    _adoption_guard(project)
    mail = project / "mail-history"
    processing = project / "processing-v1"
    from .mail_adoption import DISABLE_MARKER
    if os.path.lexists(processing / DISABLE_MARKER):
        raise ProofError("ADOPTION_SETUP_REFUSED")  # the gate is never repaired, superseded or pinned here
    receipt, objects = _adoption_receipt(raw, now)
    try:
        from .run import Pipeline
        Pipeline(processing)
        _private_dir(mail)
        for name in ("objects", "receipts"):
            _private_dir(mail / name)
        for relative, data in sorted(objects.items()):
            _private_dir((mail / relative).parent)
            _private_file(mail / relative, data)
        identity = json.dumps([receipt[k] for k in ("account_id", "folder", "uidvalidity", "uid")])
        _private_file(mail / "receipts" / (hashlib.sha256(identity.encode()).hexdigest() + ".json"),
                      (json.dumps(receipt, sort_keys=True) + "\n").encode())
        _private_file(project / ADOPTION_CONFIG, _adoption_config_bytes())
    except (OSError, ValueError, sqlite3.Error):
        raise ProofError("ADOPTION_SETUP_REFUSED") from None
    return "ok", None, {"counts": {"input": 1, "output": len(objects), "failed": 0, "skipped": 0}}


def _rehearse_adoption(project, run_id, config, timeline):
    """Run the real ``delta`` then ``adoption`` stage adapters on the sandbox and return their timeline entries.

    Each stage rechecks the sandbox gate first; an earlier failure leaves the next stage ``not_run``."""
    def stage(name, *extra):
        def run():
            _adoption_guard(project)
            return _adapter(name, project, run_id, *extra)
        return run
    return (timeline.run("delta", stage("delta"), []),
            timeline.run("adoption", stage("adoption", "--config", str(config)), ["project/processing-v1/ledger.sqlite"]))


def _followup_check(project, run_id, target):
    """Read-only proof of what the seeded reply's follow-up owner actually queued (nothing is queued here).

    Reports the real ``followup_route`` result for the one seeded request, its ``handled_by`` owner and the pending
    draft kinds that owner queued in this run. Metadata only: no ids, reason text, body or exception text."""
    try:
        routes = followup_route.route_run(str(project), run_id)
        queue = approval_queue.load_queue(str(project))
        path = Path(project) / "run-outputs" / run_id / "outcomes" / "received-items.json"
        doc = json.loads(path.read_bytes())
        if doc.get("schema") != received_items.SCHEMA or doc.get("run_id") != run_id:
            raise ValueError
        items = [i for i in doc["items"] if (i.get("agency_id"), i.get("request_id")) == (target["agency_id"], target["request_id"])]
        expected = {approval_queue.draft_id(i["item_id"], kind): kind for i in items
                    if (kind := draft_templates.select(i)) in RECEIVED_DRAFT_KINDS}
        mine = [r for r in routes if (r["agency_key"], r["request_id"]) == (target["agency_id"], target["request_id"])]
        if len(mine) != 1 or mine[0]["handled_by"] not in FOLLOWUP_OWNERS:
            raise ValueError
        route = mine[0]
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError, approval_queue.ApprovalQueueError):
        return "warn", "FOLLOWUP_PROOF_UNAVAILABLE", {"requests": []}
    owner, draft = route["handled_by"], target["autonomy"] == "draft"
    pending = [q for q in queue if q["status"] == "pending" and q["source_run_id"] == run_id
               and (q["agency_id"], q["request_id"]) == (target["agency_id"], target["request_id"])]
    owned = {
        "received_items": [q for q in pending if q["id"] in expected],
        "engine": [q for q in pending if q["kind"] == "followup-playbook"
                   and (q.get("evidence") or {}).get("source") == "followup_engine"
                   and (q.get("evidence") or {}).get("pattern") == route["pattern"]
                   and (q.get("evidence") or {}).get("asks_for") == route["asks_for"]],
        "followup_clock": [q for q in pending if q["kind"] in followup_clock.REMINDERS],
    }.get(owner, [])
    kinds = {}
    for row in owned:
        kinds[row["kind"]] = kinds.get(row["kind"], 0) + 1
    missing_received = [i for i in expected if i not in {q["id"] for q in pending}]
    code = None
    if owner == "none":
        status = "no_route"
    elif owner == "manual":
        status, code = "manual", "FOLLOWUP_MANUAL_REVIEW_REQUIRED"
    elif len(owned) > 1 or (owner == "received_items" and len(owned) != len(expected)):
        status, code = "missing_draft", "FOLLOWUP_DRAFT_COUNT_INVALID"
    elif not owned and (owner == "received_items" or draft):
        status, code = "missing_draft", "FOLLOWUP_DRAFT_MISSING"
    elif not owned:
        status, code = "drafting_off", "FOLLOWUP_DRAFTING_OFF"
    else:
        status = "queued"
    if missing_received:  # the route may have shifted because a received-item draft is absent: still a failure
        status, code = "missing_draft", "FOLLOWUP_DRAFT_MISSING"
    row = {"handled_by": owner, "pattern": route["pattern"], "extra_patterns": list(route["extra_patterns"]),
           "asks_for": list(route["asks_for"]), "queued_by_kind": kinds, "status": status}
    detail = {"autonomy": target["autonomy"], "requests": [row]}
    return ("ok" if status in ("queued", "no_route") else "warn"), code, detail


def _items(project, run_id, raw, report_path):
    """{key of PAGES: [(page, pattern)]}. One row per item of this replay: the console page that shows it and words that
    are there only because of it. A heading proves nothing: it stands on its page without the item too."""
    project = Path(project)
    with contextlib.closing(sqlite3.connect("file:%s?mode=ro" % (project / "processing-v1" / "ledger.sqlite"), uri=True)) as db:
        originals = [r[0] for r in db.execute("SELECT sha256 FROM originals ORDER BY sha256")]
    received = json.loads((project / "run-outputs" / run_id / "outcomes" / "received-items.json").read_bytes())["items"]
    stages = json.loads(Path(report_path).read_bytes())["stages"]
    queue = approval_queue.load_queue(str(project))
    message = hashlib.sha256(raw).hexdigest()
    findings, dates = [], []
    for item in received:
        if item["findings"]:  # the item's row in the table of received items ends with how many it has
            findings.append(("/documents", "<td>%s</td>(?:<td>[^<]*</td>)*<td>%d</td></tr>" % (item["item_id"], len(item["findings"]))))
        findings += [("/documents", "“%s”" % re.escape(esc(f["quote"][:gap_proposals.MAX_QUOTE])))
                     for f in item["findings"] if f["rating"] == "gap" and f["quote"] and type(f["page"]) is int]
        for stated in item["deadlines"]:  # on the line that opens this document, as a day or in the words not read as one
            day = (console_layout.day(date.fromisoformat(stated["date"]), not stated["year_inferred"]) if stated["date"]
                   else "“%s”" % stated["date_text"])
            dates.append(("/documents", '<li>(?=(?:(?!</li>).)*id=%s")(?:(?!</li>).)* · gives the date %s[ <]' % (
                item["original_sha256"][:12], re.escape(esc(day)))))
    return {"inbox": [("/document?id=" + message[:12], "<p>Document %s</p>" % message[:12])],
            "documents": [("/documents", re.escape('href="/document?id=%s"' % sha[:12])) for sha in originals if sha != message],
            "run_health": [("/run?id=" + run_id, r"<h2>\d+\. %s: %s</h2>" % (s["name"], s["status"])) for s in stages],
            "findings": findings, "deadlines": dates,
            "drafts": [("/review?id=" + q["id"], re.escape(esc(q["body"]))) for q in queue],
            "next_steps": [("/next-steps", re.escape("<pre>%s</pre>" % esc(q["body"]))) for q in queue
                           if q["kind"] in NEXT_KINDS]}


def _read_pages(port, items, folder):
    """{page: text} of every page of PAGES and of _items, kept in folder; stops at the first that does not open or does
    not show its item."""
    bodies = {}
    for key, page in PAGES.items():
        for path, words in ((page, ""), *items[key]):
            if path not in bodies:
                status, bodies[path] = _get(port, path)
                if status != 200:
                    raise ProofError("CONSOLE_%s_PAGE_%d" % (key.upper(), status))
                (folder / (re.sub(r"\W+", "_", path.strip("/")) + ".html")).write_text(bodies[path], encoding="utf-8")
            if not re.search(words, bodies[path]):
                raise ProofError("CONSOLE_%s_NOT_SHOWN" % key.upper())
    return bodies


def replay(message, out, campaign_root, *, label="replay", as_of=None, now=None, ocr=False, seed=None,
           with_adoption=False):
    """Replay one message; return the proof report dict. ``out/label`` must not exist yet.

    ``with_adoption`` (sandbox only) rehearses the real delta and adoption stages on a synthetic export first."""
    now = now or datetime.now(timezone.utc)
    base = Path(os.path.abspath(out)) / label
    if base.exists():
        raise ProofError("OUT_EXISTS")
    os.umask(0o077)
    for directory in (base, base / "project", base / "runtime", base / "inbox", base / "console"):
        directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    project, runtime = base / "project", base / "runtime"
    marker = project / MARKER
    marker.write_text("e2e-proof sandbox\n", encoding="utf-8")
    os.chmod(marker, 0o600)
    raw = Path(message).read_bytes()
    (base / "inbox" / "00.eml").write_bytes(raw)
    run_id = _run_id(now)
    state = {}
    line = Timeline(base)
    manual = []
    env_old = os.environ.get(run_orchestrator.TRIGGER_ENV)
    os.environ[run_orchestrator.TRIGGER_ENV] = "arrival"

    def arrival_trigger():
        ref = hashlib.sha256(b"e2e-proof\0" + raw).hexdigest()
        arrival.stamp(str(runtime), "inbox-watch", ref)
        if not arrival.has_work(str(runtime), stamps_only=True):
            raise ProofError("ARRIVAL_NOT_SEEN")
        batch = arrival.claim(str(runtime), run_id)
        if len(batch) != 1:
            raise ProofError("ARRIVAL_BATCH_WRONG")
        state["arrivals"] = batch
        return "ok", None, {"stamps_claimed": len(batch)}

    def save_mail():
        from .run import Pipeline
        arrival_summary.capture_baseline(str(project), run_id)
        report = Pipeline(project / "processing-v1").ingest_inbox(base / "inbox")
        from .portal.store import Queue  # the portal stage already ran live: an empty queue stands in
        Queue(project / "portal-queue-v1").close()
        if report.get("failures"):
            raise ProofError("SAVE_MAIL_FAILED")
        return "ok", None, {"failures": 0, "messages": report.get("messages") or 1}

    def save_mail_adopted():
        # --with-adoption: the real adoption already enrolled the message; this stage only verifies and opens the queue.
        from .portal.store import Queue  # the portal stage already ran live: an empty queue stands in
        Queue(project / "portal-queue-v1").close()
        db = sqlite3.connect("file:%s?mode=ro" % (project / "processing-v1" / "ledger.sqlite"), uri=True)
        try:
            held = [r[0] for r in db.execute("SELECT eml_sha256 FROM mail_messages")]
        finally:
            db.close()
        if held != [hashlib.sha256(raw).hexdigest()]:
            raise ProofError("SAVE_MAIL_NOT_ADOPTED")  # e.g. the real adopter set the message aside as a coded gap
        return "ok", None, {"failures": 0, "messages": 1}

    def adoption_setup():
        status, code, detail = _prepare_adoption(project, raw, now)
        arrival_summary.capture_baseline(str(project), run_id)  # before the adoption enrolls the message
        return status, code, detail

    def outputs():
        return _adapter("outputs", project, run_id, "--campaign-root", str(campaign_root))

    def next_steps_check():
        rows = [r for r in approval_queue.load_queue(str(project)) if r.get("kind") in NEXT_KINDS]
        kinds = {k: sum(1 for r in rows if r["kind"] == k) for k in NEXT_KINDS}
        state["next_rows"] = rows
        if not rows:
            # A message with no gap or misuse finding has nothing to recommend: say so; it is not a manual step.
            return "warn", "NO_NEXT_STEPS_FOR_THIS_MESSAGE", {"queued_by_kind": kinds}
        return "ok", None, {"queued_by_kind": kinds}

    def telegram_text():
        rehearsed = ADOPTION_STAGES if with_adoption else ()  # delta and adoption report what they actually did
        actual = {s["stage"]: run_orchestrator.stage_entry(
            s["stage"], s["status"] if s["status"] != "not_run" else "skipped", _counts(s), s["seconds"],
            s["code"] if s["status"] != "ok" else None)
            for s in line.stages if s["stage"] in rehearsed + ("extract", "digest_gates", "outputs")}
        stages = [actual[name] if name in rehearsed else
                  run_orchestrator.stage_entry(name, "skipped", None, None, "REPLAY_STARTS_AFTER_MAILBOX_SYNC")
                  for name in ARRIVAL_DONE]
        stages += [actual[name] for name in ("extract", "digest_gates", "outputs") if name in actual]
        stages.append(run_orchestrator.pending_notify())
        started = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        summary = {"received_by_kind": None, "pending_drafts": None}
        with contextlib.suppress(Exception):
            summary = arrival_summary.summarize(str(project), run_id)
        report = run_orchestrator.build_report(run_id, "arrival", started, stages, {}, 0, [],
                                               trigger="arrival", arrivals=state.get("arrivals", []),
                                               arrival_summary=summary)
        text = notify_text.compose(report, "records", 0)
        (base / "telegram-summary.txt").write_text(text + "\n", encoding="utf-8")
        (runtime / "reports").mkdir(mode=0o700)  # as a real run keeps them, outside the project: /run reads reports/
        state["report"] = str(runtime / "run-report.json")
        for path in (project / "run-report.json", state["report"], runtime / "reports" / (run_id + ".json")):
            Path(path).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        return "ok", None, {"lines": len(text.splitlines()), "sent": False}

    def console():
        with tempfile.TemporaryDirectory(prefix="console-", dir=base) as folder:  # an installed copy is read-only: never left behind
            return console_in(folder)

    def console_in(folder):
        items = _items(project, run_id, raw, state["report"])
        server = _build_server(project, run_id, state["report"], as_of, folder)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.server_address[1]
        try:
            bodies = _read_pages(port, items, base / "console")
            decision = {"denied": None}
            rows = state.get("next_rows") or []
            if rows:
                token = re.search(r'name="csrf_token" value="([^"]+)"', bodies["/next-steps"])
                if not token:
                    raise ProofError("CONSOLE_NO_CSRF")
                ident = next((r for r in rows if r["kind"] == "next-followup-probe"), rows[0])["id"]  # PROBE first
                code = _post(port, "/approvals/reject", {"csrf_token": token.group(1), "id": ident,
                                                        "reason": "e2e-proof deny check", "return": "/next-steps"})
                journal = os.path.join(server.decisions_dir, console_journal.FILE)
                with contextlib.redirect_stdout(io.StringIO()):  # the next records run applies what the console saved
                    console_apply.main(["--project", str(project), "--from-journal", journal])
                after = {r["id"]: r["status"] for r in approval_queue.load_queue(str(project))}
                if code != 303 or after.get(ident) != "rejected":
                    raise ProofError("CONSOLE_DENY_FAILED")
                decision["denied"] = 1
            return "ok", None, {"pages": sorted(PAGES), "items": {key: len(rows) for key, rows in items.items()},
                                "decision": decision, "sent": False}
        finally:
            server.shutdown()
            server.server_close()

    try:
        line.run("arrival_trigger", arrival_trigger, ["runtime/arrival"])
        if with_adoption:
            line.run("adoption_setup", adoption_setup, ["project/mail-history/objects", "project/mail-history/receipts",
                                                       "project/" + ADOPTION_CONFIG])
            _rehearse_adoption(project, run_id, project / ADOPTION_CONFIG, line)
            line.run("save_mail", save_mail_adopted, ["project/processing-v1/ledger.sqlite"])
        else:
            line.run("save_mail", save_mail, ["project/processing-v1/ledger.sqlite"])
        if seed is not None:
            line.run("seed", lambda: _apply_seed(project, seed, state),
                     ["project/agency-fact-sheets.json", "project/" + TRACKER_NAME, "project/" + followup_clock.SETTINGS_FILE])
        extract_args = ("--ocr", "--timeout", str(OCR_STAGE_TIMEOUT), "--ocr-page-timeout", str(OCR_PAGE_TIMEOUT),
                        "--document-timeout", str(OCR_DOCUMENT_TIMEOUT)) if ocr else ()
        line.run("extract", lambda: _adapter("extract", project, run_id, *extract_args), ["project/processing-v1/extract"])
        line.run("digest_gates", lambda: _adapter("digest_gates", project, run_id))
        line.run("outputs", outputs, [f"project/run-outputs/{run_id}/outcomes/{name}" for name in (
            "received-items.json", "comparison.json", "gap-proposals.json", "response-items.json",
            "register.json", "release-links.json", "textstate.json")] + ["project/approvals"])
        if state.get("followup"):
            line.run("followups", lambda: _followup_check(project, run_id, state["followup"]), [])
        line.run("next_steps", next_steps_check, ["project/approvals"])
        line.run("telegram_text", telegram_text, ["telegram-summary.txt", "project/run-report.json", "runtime/run-report.json",
                                                    "runtime/reports/%s.json" % run_id])
        line.run("console", console, ["console"])
    finally:
        if env_old is None:
            os.environ.pop(run_orchestrator.TRIGGER_ENV, None)
        else:
            os.environ[run_orchestrator.TRIGGER_ENV] = env_old
    unread = _unread_originals(project, run_id)
    for stage in line.stages:
        if stage["status"] in ("fail", "not_run"):
            manual.append({"stage": stage["stage"], "why": stage["code"]})
        manual.extend({"stage": stage["stage"], "why": why} for why in _unfinished_work(stage))
        if stage["stage"] == "extract" and stage["status"] in ("ok", "warn") and unread is None:
            # An extract that finished must have left its per-original list; never report a clean inventory without it.
            manual.append({"stage": "extract", "why": EXTRACT_LIST_UNAVAILABLE})
    report = {"schema": SCHEMA, "run_id": run_id, "sandbox": str(base), "message_sha256": hashlib.sha256(raw).hexdigest(),
              "sent": False, "published": False, "stages": line.stages, "manual_steps": manual,
              "total_seconds": round(sum(s["seconds"] for s in line.stages), 3),
              "result": "PASS" if not manual else "FAIL", "ocr": bool(ocr),
              # Originals extract did not read (metadata only). [] with a failed/not-run extract means coverage unknown.
              "unread": unread or []}
    if with_adoption:
        report["with_adoption"] = True
    (base / "proof-report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    (base / "proof-report.md").write_text(render_markdown(report), encoding="utf-8")
    return report


def _unfinished_work(stage):
    """Manual-step reasons for a stage that reported ok/warn but left work undone (counts and codes only)."""
    if stage["status"] not in ("ok", "warn"):
        return []
    if stage["stage"] == "extract":
        held = {o.get("code"): o.get("count") or 0 for o in (stage.get("detail") or {}).get("outcomes") or []}
        return ["extract:" + code for code in EXTRACT_UNFINISHED if held.get(code, 0) > 0]
    if stage["stage"] == "followups" and stage["status"] == "warn" and stage["code"] in FOLLOWUP_FAILURES:
        return [stage["code"]]
    if stage["stage"] == "outputs" and stage["status"] == "warn" and OUTPUTS_UNFINISHED.match(stage["code"] or ""):
        return ["outputs:" + stage["code"]]
    return []


def _unread_originals(project, run_id):
    """Every original this run's extract did not read, as ``{sha256_prefix, kind, outcome}`` rows (read-only).

    Reads only ``processing-v1/runs/extract-<run>.json`` (``records-extract-outcomes-v1``) for this exact run. Returns
    ``None`` when the list is missing, unreadable or malformed, so the caller never mistakes it for a clean inventory.
    Rows carry no file name, path, subject, diagnostic or text; they are sorted by the full original hash.
    """
    path = Path(project) / "processing-v1" / "runs" / ("extract-%s.json" % native_extract.safe_run_name(run_id))
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > EXTRACT_LIST_MAX_BYTES:
            return None
        body = json.loads(path.read_bytes())
        if type(body) is not dict or body.get("schema") != EXTRACT_LIST_SCHEMA or body.get("run_id") != run_id:
            return None
        documents = body.get("documents")
        if type(documents) is not list:
            return None
        rows = []
        for doc in documents:
            if type(doc) is not dict:
                return None
            digest, form, outcome = doc.get("original_sha256"), doc.get("form"), doc.get("outcome")
            if (type(digest) is not str or not SHA256.match(digest) or type(outcome) is not str
                    or outcome not in native_extract.OUTCOMES
                    or not (form is None or (type(form) is str and FORM.match(form)))):
                return None
            if outcome != native_extract.EXTRACTED:
                rows.append((digest, {"sha256_prefix": digest[:12], "kind": form or "unknown", "outcome": outcome}))
    except (OSError, ValueError, RecursionError):
        return None
    return [row for _, row in sorted(rows, key=lambda r: (r[0], r[1]["outcome"]))]


def _counts(stage):
    counts = (stage.get("detail") or {}).get("counts") or {}
    return {key: counts.get(key, 0) for key in ("input", "output", "failed", "skipped")}


def _build_server(project, run_id, report_path, as_of, folder):
    """The console as it runs live: on an exported copy of the project, its decisions in a journal beside the copy, both in folder."""
    from . import admin_panel, console_export
    built, root, journal = (tempfile.mkdtemp(dir=os.path.realpath(folder)) for _ in range(3))
    console_export.build(str(project), run_id, built)
    with io.BytesIO() as tar:
        console_export.write_tar(built, tar)
        tar.seek(0)
        console_export.install(root, tar)
    return admin_panel.build_server(root, "auto", actor="e2e-proof", run_report_path=report_path, as_of=as_of,
                                    system=False, decisions_dir=journal)


def render_markdown(report):
    rows = ["| Stage | Status | Seconds | Output files |", "| --- | --- | ---: | --- |"]
    for s in report["stages"]:
        rows.append("| %s | %s%s | %.3f | %s |" % (s["stage"], s["status"], " (%s)" % s["code"] if s["code"] else "",
                                                 s["seconds"], ", ".join("`%s`" % o for o in s["outputs"]) or "-"))
    manual = ["- %s: %s" % (m["stage"], m["why"]) for m in report["manual_steps"]] or ["- none"]
    unread = ["| %s | %s | %s | %s |" % (u["sha256_prefix"], u["kind"], u["outcome"],
                                        "agency-side" if u["outcome"] in AGENCY_SIDE else "-")
              for u in report.get("unread") or []]
    unread = (["| Original (sha256 prefix) | Kind | Outcome | Classification |", "| --- | --- | --- | --- |", *unread]
              if unread else ["- none"])
    note = (["Adoption rehearsal: the real delta and adoption stages ran on a synthetic, fictional export built for "
             "this replay. Mailbox sync, portal transport, live credentials and owner approval were not rehearsed.", ""]
            if report.get("with_adoption") else [])
    follow = next((s for s in report["stages"] if s["stage"] == "followups"), None)
    follow = (["Follow-up route for the seeded reply (what each owner queued; nothing is sent):", "",
               "| Owner | Pattern | Asks | Status | Queued by kind |", "| --- | --- | --- | --- | --- |",
               *["| %s | %s | %s | %s | %s |" % (
                   r["handled_by"], r["pattern"] or "-", ",".join(map(str, r["asks_for"])) or "-",
                   DRAFTING_OFF if r["status"] == "drafting_off" else r["status"],
                   ", ".join("%s=%d" % kv for kv in sorted(r["queued_by_kind"].items())) or "-")
                 for r in (follow.get("detail") or {}).get("requests", [])], ""]
              if follow and follow["status"] != "not_run" else [])
    return "\n".join(["# Records e2e proof %s" % report["run_id"], "", "Result: **%s**. Sent: no. Published: no." %
                      report["result"], "", *note, *rows, "", "Total seconds: %.3f" % report["total_seconds"], "",
                      *follow, "Manual steps needed:", *manual, "",
                      "Unread originals (extract outcome other than EXTRACTED; hash prefix, kind and code only):", *unread,
                      "", "`agency-side` rows are damaged or incomplete documents the agency supplied. PASS can coexist with "
                      "them and is not a claim that every supplied byte was read. With a failed or not-run extract an "
                      "empty list means coverage is unknown, not that everything was read.", ""])


def main(argv=None):
    parser = argparse.ArgumentParser(prog="records e2e-proof", description=__doc__.split("\n")[0])
    parser.add_argument("--message", help="one stored incoming message (.eml, attachments inside)")
    parser.add_argument("--mail-store", help="directory holding stored .eml files (read only)")
    parser.add_argument("--nth", type=int, default=1, help="with --mail-store: 1 = newest message, 2 = next, ...")
    parser.add_argument("--campaign-root", required=True)
    parser.add_argument("--out", required=True, help="private directory for the sandbox and proof files")
    parser.add_argument("--label", default="replay-1")
    parser.add_argument("--as-of", help="YYYY-MM-DD clock of the console that is asked")
    parser.add_argument("--seed", help="records-e2e-seed-v1 JSON: synthetic agency, request and typed joins for the sandbox ONLY")
    parser.add_argument("--ocr", action="store_true", help="run extract with local OCR (stage 600 s, document budget fits one page)")
    parser.add_argument("--with-adoption", action="store_true", help="rehearse the real delta and adoption stages on a "
                        "synthetic fictional export and owner config in the sandbox ONLY")
    args = parser.parse_args(argv)
    try:
        path = pick_message(args.message, args.mail_store, args.nth)
        report = replay(path, args.out, args.campaign_root, label=args.label, as_of=args.as_of, ocr=args.ocr,
                        seed=args.seed, with_adoption=args.with_adoption)
    except ProofError as error:
        print("records e2e-proof: refused (%s)" % error.code, file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    return 0 if report["result"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
