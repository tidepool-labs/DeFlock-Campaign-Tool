"""``records holds``: per-item list of held extract documents, metadata only (HOLD-INSPECT-1).

The listing is read-only: the ledger is opened only through ``run_stages.snapshot_ro``; no evidence payload,
original, unit text, mail or path is read or printed (12-hex hash prefixes and fixed codes only). Counts are
reconciled with the newest run outcome list, or with a run report's needs_g under ``--report``
(``COUNT_MISMATCH`` is a finding). Exit 0 on a readable ledger, 2 with ``LEDGER_UNREADABLE <reason>``.
``records holds release`` (HOLD-RELEASE-1) is the one writer: it resets the attempt counter of retryable
holds, or resolves the alert of a refusal an engine fix can clear (``RECHECKABLE``), dry run unless ``--apply``.
Contract: docs/RECORDS-HOLDS.md.
"""
import argparse
from collections import Counter
import contextlib
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys

from . import native_extract as ne
from . import preserve_routes
from .runtime_fds import receive_runtime_fds, RuntimeSocketError, RUNTIME_SOCKET_UNSAFE

SCHEMA = "records-holds-v1"
RUN_ID_RE = re.compile(r"^run_[0-9]{8}T[0-9]{6}Z_[0-9a-f]{8}$")
HEX64 = re.compile(r"[0-9a-f]{64}")
STAMP = re.compile(r"[0-9T:.+Z-]{10,40}")
ADOPTION = ("ADOPTION_CODED_GAPS",)
RETRY = (ne.ERROR, ne.TIMEOUT, ne.AWAITING_OCR, ne.DEFERRED, ne.PARSER_MISSING)  # S3 / next run / OCR / install
DISPOSITION = {**{code: "retryable" for code in RETRY}, ne.PRESERVE_PENDING: "custodian"}  # else review_required


class Unreadable(Exception):
    """The ledger cannot be read without writing; the argument is a fixed reason code."""


class _Snapshot:
    """The ``_query`` surface native_extract's read helpers use, over a read-only snapshot."""
    def __init__(self, db):
        self.db = db

    def _query(self, sql, values=()):
        return [dict(row) for row in self.db.execute(sql, values)]


def _code(value):
    return value if isinstance(value, str) and ne.REFUSAL_CODE_PATTERN.fullmatch(value) else ne.UNLISTED_CODE


def _stamp(value):
    return value if isinstance(value, str) and STAMP.fullmatch(value) else None


def _alert_hold(snapshot, subject):
    """``(outcome, alert row, holds)``: the alert holding under native_extract's rule, else the first open one."""
    first = (None, None, False)
    for row in ne.open_alerts(snapshot, subject):
        codes = ne.alert_codes(row["key"])
        outcome = ne.classify_codes(codes)
        if not ne.ocr_released(codes) and (outcome not in ne.RETRYABLE or row["count"] >= ne.MAX_ATTEMPTS):
            return outcome, row, True
        first = first if first[1] else (outcome, row, False)
    return first


def _run_list(processing, run_id):
    """``{sha256: (outcome, detail_code, internal)}`` from the run's private outcome list, or None.

    ``internal`` is an EXTRACT_ERROR row's validated ``{type, where}`` (``extraction_failures.internal_code``),
    else None: the only name an argument-less error has."""
    from .extraction_failures import internal_code
    path = Path(processing) / "runs" / f"extract-{ne.safe_run_name(run_id)}.json"
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
        if body.get("schema") != "records-extract-outcomes-v1" or body.get("run_id") != run_id:
            return None
        listed = {}
        for doc in body["documents"]:
            subject, outcome = doc["original_sha256"], doc["outcome"]
            if HEX64.fullmatch(subject) and outcome in ne.OUTCOMES:
                codes = doc.get("issue_codes") or ([doc["refusal_code"]] if "refusal_code" in doc else [])
                listed[subject] = (outcome, ",".join(sorted({_code(c) for c in codes})) or None,
                                   internal_code(doc["internal"]) if "internal" in doc else None)
        return listed
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def latest_run_id(processing):
    """Newest run ID with an extract outcome list in ``processing-v1/runs`` (file names only), or None."""
    try:
        names = [p.name[len("extract-"):-len(".json")] for p in (processing / "runs").glob("extract-run_*.json")]
    except OSError:
        return None
    return max((name for name in names if RUN_ID_RE.fullmatch(name)), default=None)


def collect(processing, listed, *, router=None):
    """Every held extract document, coded with the run outcome list ``listed`` when given; raises ``Unreadable``.

    ``router`` (``preserve_routes.Classifier``, ``--routes`` only) adds ``route`` and ``clearing_command`` to
    each PRESERVE_PENDING item inside the same snapshot."""
    from .run_stages import LedgerBusy, snapshot_ro
    items = []
    try:
        with snapshot_ro(processing / "ledger.sqlite") as db:
            db.row_factory = sqlite3.Row
            snapshot = _Snapshot(db)
            for subject, preserved in ne.pending_subjects(snapshot):
                item = {"sha256_prefix": subject[:12], "attempts": 0, "first_run": None, "last_run": None,
                        "detail_code": None, "preserved": preserved}
                if not preserved:
                    seen = snapshot._query("SELECT first_seen_at FROM originals WHERE sha256=?", (subject,))
                    state = snapshot._query("SELECT status FROM stage_state WHERE original_sha256=? "
                                            "AND stage='preserve'", (subject,))
                    item.update(code=ne.PRESERVE_PENDING, first_run=_stamp(seen[0]["first_seen_at"]),
                                detail_code="preserve_" + _code(state[0]["status"] if state else "missing"))
                    if router is not None:
                        route = router.route(snapshot, subject)
                        item.update(route=route, clearing_command=preserve_routes.clearing_command(route))
                else:
                    outcome, row, holds = _alert_hold(snapshot, subject)
                    run = listed.get(subject) if listed else None
                    if run and not holds and run[0] != ne.EXTRACTED:
                        item.update(code=run[0], detail_code=run[1])  # what the latest run counted
                        if run[2]:
                            item["internal"] = run[2]
                    elif outcome is not None:
                        item.update(code=outcome, detail_code=ne.held_refusal_detail(row["key"])["refusal_code"]
                                    if outcome == ne.NOT_ACCEPTED else
                                    ",".join(sorted({_code(code) for code in ne.alert_codes(row["key"])})))
                    else:
                        continue  # pending, not held: parsed on the next run
                    if row is not None:
                        seen = snapshot._query("SELECT first_seen,last_seen FROM alerts WHERE key=?", (row["key"],))[0]
                        item.update(attempts=int(row["count"]), first_run=_stamp(seen["first_seen"]),
                                    last_run=_stamp(seen["last_seen"]))
                item["disposition"] = DISPOSITION.get(item["code"], "review_required")
                items.append(item)
    except LedgerBusy as error:
        raise Unreadable("busy") from error
    except (sqlite3.Error, OSError, ValueError, KeyError, TypeError, IndexError) as error:
        raise Unreadable("missing" if "database_missing" in str(error) else "error") from error
    order = {code: index for index, code in enumerate(ne.OUTCOMES)}
    return sorted(items, key=lambda i: (order.get(i["code"], 99), i["sha256_prefix"]))


def load_report(path):
    """``(run_id, {(stage, code): count})`` from a run report, or None when unreadable or malformed."""
    try:
        return parse_report(Path(path).read_bytes())
    except OSError:
        return None


def parse_report(data):
    """``load_report`` over the report's bytes (the release receipt hashes the same bytes it parsed)."""
    try:
        report = json.loads(data.decode("utf-8"))
        run_id = report["run_id"]
        needs = {(row["stage"], row["code"]): row["count"] for row in report["needs_g"]}
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not (isinstance(run_id, str) and RUN_ID_RE.fullmatch(run_id)) or not all(
            isinstance(s, str) and isinstance(c, str) and type(n) is int and n >= 0 for (s, c), n in needs.items()):
        return None
    return run_id, needs


def compare(counts, needs, extract_needs):
    """``(mismatches, not_in_ledger)`` between ledger item counts and needs_g counts."""
    mismatches = [{"code": o, "ledger": counts.get(o, 0), "report": needs.get(("extract", c), 0)}
                  for o, c, _ in extract_needs if counts.get(o, 0) != needs.get(("extract", c), 0)]
    return mismatches, {c: n for (s, c), n in sorted(needs.items()) if s == "adoption" and c in ADOPTION}


def build(project, report_path=None, code=None, *, routes=False, mail_history=None):
    """The document; baseline: ``--report``'s needs_g, else the newest run outcome list (its needs_g source).

    ``routes`` (with ``mail_history``) adds the clearing route of each PRESERVE_PENDING original and
    ``route_counts`` over all of them, before ``code`` filters the items."""
    from .run_stages import EXTRACT_NEEDS
    processing = Path(project) / "processing-v1"
    report = load_report(report_path) if report_path else None
    run_id = report[0] if report else latest_run_id(processing)
    listed = _run_list(processing, run_id) if run_id else None
    if routes:
        with preserve_routes.Classifier(mail_history) as router:
            items = collect(processing, listed, router=router)
    else:
        items = collect(processing, listed)
    counts = dict(Counter(item["code"] for item in items))
    tally = Counter(run[0] for run in (listed or {}).values())
    needs = report[1] if report else None if listed is None else {("extract", c): tally[o] for o, c, _ in EXTRACT_NEEDS}
    source = "report" if report else "run_list" if needs is not None else None
    mismatches, gaps = compare(counts, needs, EXTRACT_NEEDS) if needs is not None else ([], {})
    baseline = dict(source=source, run_id=run_id if source else None, mismatches=mismatches, not_in_ledger=gaps,
                    report_file="none" if not report_path else "read" if report else "unreadable")
    doc = {"schema": SCHEMA, "counts": counts, "items": [i for i in items if code in (None, i["code"])],
           "report": baseline, "run_list_used": listed is not None,
           "note": "listing only; clears nothing; review-required"}
    if routes:
        doc["route_counts"] = preserve_routes.route_counts(i["route"] for i in items if "route" in i)
    return doc


def findings(doc):
    """Fixed finding lines; a missing baseline is printed, never a silent zero."""
    report, lines = doc["report"], []
    lines += ["REPORT_UNREADABLE"] if report["report_file"] == "unreadable" else []
    lines += [] if doc["run_list_used"] else ["RUN_LIST_MISSING (unalerted pending documents are not coded)"]
    lines += [] if report["source"] else ["NOT_RECONCILED (no run report and no run outcome list)"]
    lines += [f"COUNT_MISMATCH {m['code']} {m['ledger']} {m['report']}" for m in report["mismatches"]]
    return lines + [f"NOT_IN_LEDGER {code} {n} (per-message view: adopt-mail dry run)"
                    for code, n in report["not_in_ledger"].items()]


def _age_days(stamp, now):
    try:
        then = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        then = then if then.tzinfo else then.replace(tzinfo=timezone.utc)
        return str(max(0, (now - then).days))
    except (AttributeError, ValueError):
        return "-"


def render(doc, now=None):
    now = now or datetime.now(timezone.utc)
    routed = "route_counts" in doc
    lines = ["sha256_prefix code attempts age_days last_run detail_code preserved disposition internal"
             + (" route clearing_command" if routed else "")]
    for i in doc["items"]:
        internal = i.get("internal")
        lines.append(" ".join(str(v) for v in (
            i["sha256_prefix"], i["code"], i["attempts"], _age_days(i["first_run"], now), i["last_run"] or "-",
            i["detail_code"] or "-", "yes" if i["preserved"] else "no", i["disposition"],
            f"{internal['type']}@{internal['where']}" if internal else "-")
            + ((i.get("route", "-"), i.get("clearing_command", "-")) if routed else ())))
    lines.append("counts " + (" ".join(f"{c}={n}" for c, n in doc["counts"].items()) or "none"))
    if routed:
        lines.append("route_counts " + " ".join(f"{r}={doc['route_counts'][r]}" for r in preserve_routes.ROUTES))
    return lines + findings(doc) + [doc["note"]]


# --- release (HOLD-RELEASE-1): reset the attempt counter of retryable holds; dry run unless --apply ----------

RELEASE_SCHEMA = "records-holds-release-v1"
RELEASABLE = (ne.ERROR, ne.TIMEOUT)  # native_extract.RETRYABLE: the only holds a later attempt can clear
# EXTRACT_NOT_ACCEPTED holds whatever its count, so a reset frees nothing. Only these refusal details, which an
# engine fix to the OCR receipt/page check, the acceptance source bound, evidence total, reparse bound or list of
# accepted parsers can clear on a fresh parse, are released, by resolving the alert; a repeat refusal reopens it with
# count + 1. So is a refusal with no reason on record (``unlisted``: a legacy key from before refusals carried a code,
# or a reason that was not a fixed code): the fresh parse either accepts it or holds it again under the current
# engine's code. Every other refusal still needs review.
RECHECKABLE = frozenset({"ocr_receipt_unverified", "source_acceptance_limit", "invalid_evidence_size",
                         "installed_pdf_reparse_timeout", "installed_workbook_reparse_timeout",
                         "unsupported_complete_parser",
                         "aggregate_evidence_bound", "child_member_not_preserved", ne.UNLISTED_CODE})
# A workbook held for want of a qualifying native workbook policy also holds whatever its count. Once the operator
# stage plan loads the policy (--workbook-policy), resolving its alert lets the next run parse it under the policy.
RESOLVABLE = (ne.NOT_ACCEPTED, ne.WORKBOOK_HELD)
# A hold named by one exact issue code, released by resolving its alert after an engine change to a workbook limit
# or to the native reader (a large audit workbook the old reader failed on) or its libraries (``extraction_error``:
# an AES PDF the reader raised on for want of a crypto library). A repeat failure holds it again.
CODE_RECHECKABLE = {"workbook_package_bound": ne.WORKBOOK_HELD, "workbook_row_bound": ne.WORKBOOK_HELD,
                    "workbook_output_bound": ne.WORKBOOK_HELD, "decoder_unavailable_or_failed": ne.CORRUPT,
                    "extraction_error": ne.CORRUPT}
MAX_PER_CALL = 25
REPORT_MAX_AGE, REPORT_SKEW = 24 * 3600, 600  # a release with no run after it retries nothing


class Refused(Exception):
    """``(exit status, fixed code)``; raised before the ledger is changed, except RECEIPT_NOT_PUBLISHED."""


def candidates(snapshot, code, *, ocr_enabled=False):
    """``(chosen, other)``: ``[(subject, [(alert key, count)])]`` for held documents whose every holding
    alert (native_extract's rule, as ``_alert_hold``) classifies as ``code``; ``other`` counts documents
    a different code holds as well (resetting would not release them). For ``EXTRACT_NOT_ACCEPTED`` only alerts
    whose refusal detail is in ``RECHECKABLE`` are this code; any other refusal is a different code. With
    ``ocr_enabled`` (the stage plan runs OCR) an alert held only for the missing OCR runtime does not hold, exactly
    as ``native_extract.held_outcome(..., ocr_enabled=True)``."""
    chosen, other = [], 0
    for subject, preserved in ne.pending_subjects(snapshot):
        holding = []
        for row in ne.open_alerts(snapshot, subject) if preserved else ():
            codes = ne.alert_codes(row["key"])
            if ocr_enabled and ne.ocr_released(codes):
                continue
            outcome = ne.classify_codes(codes)
            if outcome not in ne.RETRYABLE or row["count"] >= ne.MAX_ATTEMPTS:  # OCR off: an OCR-only alert holds
                holding.append((outcome, row["key"], int(row["count"])))
        mine = [(key, count) for outcome, key, count in holding if (
            outcome == CODE_RECHECKABLE[code] and ne.alert_codes(key) == [code] if code in CODE_RECHECKABLE else
            outcome == code and (code != ne.NOT_ACCEPTED or ne.held_refusal_detail(key)["refusal_code"] in RECHECKABLE)
        )]
        other += bool(mine) and len(mine) < len(holding)
        chosen += [(subject, mine)] if mine and len(mine) == len(holding) else []
    return chosen, other


def _report(path, processing, now, *, reports_fd=None):
    """``(run_id, sha256)`` of the newest run's report, no older than ``REPORT_MAX_AGE``."""
    try:
        if reports_fd is None:
            data = Path(path).read_bytes()
        else:
            name = os.fspath(path)
            if not name or name in (".", "..") or any(c in name for c in ("/", "\\", "\0")):
                raise ValueError("bare_filename_required")
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=reports_fd)
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError("regular_file_required")
                data = stream.read()
        run_id = parse_report(data)[0]
        stamp = datetime.strptime(run_id[4:19], "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
    except (OSError, TypeError, ValueError):
        raise Refused(2, "REPORT_UNREADABLE") from None
    if not -REPORT_SKEW <= (now - stamp).total_seconds() <= REPORT_MAX_AGE:
        raise Refused(2, "REPORT_STALE")
    if latest_run_id(processing) != run_id:
        raise Refused(2, "REPORT_NOT_LATEST")
    return run_id, hashlib.sha256(data).hexdigest()


def _receipt_dir(value, project):
    """An owner-only directory outside the project, created 0700 when absent."""
    path = Path(os.path.abspath(value))
    real, inside = Path(os.path.realpath(path)), Path(os.path.realpath(project))
    if real == inside or inside in real.parents:
        raise Refused(2, "RECEIPT_UNSAFE")
    try:
        if not os.path.lexists(path):
            path.mkdir(mode=0o700)
        info = os.lstat(path)
    except OSError:
        raise Refused(2, "RECEIPT_UNSAFE") from None
    if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.geteuid():
        raise Refused(2, "RECEIPT_UNSAFE")
    return path


@contextlib.contextmanager
def _locked(processing, runtime_lock, *, runtime_fd=None):
    """The wrapper's ``run-records.lock`` (required; opened, never created), then the extract stage's root
    lock. The wrapper holds the first across preflight and every stage, the extract stage only the second,
    so the first is what keeps an apply out of an active run; without it the apply fails closed."""
    from .run import RunError, root_lock
    if runtime_lock is None and runtime_fd is None:
        raise Refused(2, "RUNTIME_LOCK_REQUIRED")
    try:
        fd = (os.open(runtime_lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC) if runtime_fd is None else
              os.open("run-records.lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                      dir_fd=runtime_fd))
    except OSError:
        raise Refused(2, "RUNTIME_LOCK_UNREADABLE") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Refused(2, "RUNTIME_LOCK_UNREADABLE")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:  # BlockingIOError when held; any other error cannot prove it free
            raise Refused(3, "LEDGER_BUSY") from None
        if not (processing / "ledger.sqlite").is_file():
            raise Refused(2, "LEDGER_UNREADABLE missing")
        try:
            with root_lock(processing):
                yield "held"
        except RunError:
            raise Refused(3, "LEDGER_BUSY") from None
    finally:
        os.close(fd)


def _write_receipt(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())


def _commit(processing, selected, code, directory, report_sha, now, *, runtime_source=None):
    """Receipt staged and fsynced before the single ledger transaction; published by rename after commit.

    A retryable hold gets its attempt counter reset; a recheckable refusal (``RECHECKABLE``) gets its alert
    resolved, since ``EXTRACT_NOT_ACCEPTED`` holds whatever its count; so does a ``WORKBOOK_POLICY_REQUIRED`` hold."""
    from .ledger import store
    resolve = code in RESOLVABLE or code in CODE_RECHECKABLE
    lines = "".join(json.dumps({"schema": RELEASE_SCHEMA, "sha256_prefix": subject[:12], "code": code,
                                "attempts_before": max(n for _, n in alerts), "released_at": now.isoformat(),
                                "run_report_sha256": report_sha,
                                **({"action": "alert_resolved"} if resolve else {}),
                                **({"runtime_source": runtime_source} if runtime_source else {})}, sort_keys=True) + "\n"
                    for subject, alerts in selected)
    name = f"holds-release-{now:%Y%m%dT%H%M%SZ}-{os.urandom(4).hex()}.jsonl"
    staged = directory / ("." + name + ".tmp")
    try:
        _write_receipt(staged, lines)
    except OSError:
        raise Refused(2, "RECEIPT_UNSAFE") from None
    try:
        with store.ledger(processing / "ledger.sqlite") as con:
            con.execute("BEGIN IMMEDIATE")
            for key, count in (alert for _, alerts in selected for alert in alerts):
                # Retryable: only the attempt counter; the alert stays open under its key, so a new failure counts
                # again. Recheckable refusal: the alert is resolved; a new refusal reopens it with count + 1.
                sql = ("UPDATE alerts SET state='resolved' WHERE key=? AND state='open' AND count=?"
                       if resolve else "UPDATE alerts SET count=0 WHERE key=? AND state='open' AND count=?")
                if con.execute(sql, (key, count)).rowcount != 1:
                    raise Refused(3, "LEDGER_CHANGED")
            con.commit()
    except BaseException as error:
        os.unlink(staged)
        if isinstance(error, (Refused, KeyboardInterrupt, SystemExit)):
            raise
        busy = isinstance(error, sqlite3.OperationalError) and "locked" in str(error)
        raise Refused(3 if busy else 1, "LEDGER_BUSY" if busy else "RELEASE_FAILED") from None
    try:
        os.replace(staged, directory / name)
    except OSError:  # committed: the staged file is the receipt
        raise Refused(1, "RECEIPT_NOT_PUBLISHED ." + name + ".tmp") from None
    return name


@contextlib.contextmanager
def _runtime(socket_path):
    try:
        with receive_runtime_fds(socket_path) if socket_path is not None else contextlib.nullcontext() as runtime:
            yield runtime
    except RuntimeSocketError as error:
        raise Refused(2, error.code) from None


def release(project, code, *, apply=False, limit=None, receipt=None, report=None, runtime_lock=None,
            runtime_socket=None, now=None, ocr_enabled=False):
    """The ``records-holds-release-v1`` document. Never deletes, moves or re-extracts anything."""
    from .run_stages import LedgerBusy, snapshot_ro
    if runtime_socket is not None and runtime_lock is not None:
        raise Refused(2, RUNTIME_SOCKET_UNSAFE)
    if code in (ne.PRESERVE_PENDING, "EXTRACT_PRESERVE_PENDING"):
        raise Refused(2, "CODE_CUSTODIAN")
    if code not in RELEASABLE and code not in RESOLVABLE and code not in CODE_RECHECKABLE:
        raise Refused(2, "CODE_NOT_RETRYABLE")
    if limit is not None and not 1 <= limit <= MAX_PER_CALL:
        raise Refused(2, "MAX_OUT_OF_RANGE")
    processing, now = Path(project) / "processing-v1", now or datetime.now(timezone.utc)
    doc = {"schema": RELEASE_SCHEMA, "mode": "apply" if apply else "dry_run", "code": code, "released": 0,
           "receipt_file": None, "run_id": None, "runtime_lock": "not_checked"}
    for value, missing in ((limit, "MAX_REQUIRED"), (receipt, "RECEIPT_REQUIRED"), (report, "REPORT_REQUIRED"),
                           (runtime_lock if runtime_socket is None else runtime_socket, "RUNTIME_LOCK_REQUIRED")):
        if apply and value is None:
            raise Refused(2, missing)
    with _runtime(runtime_socket) as runtime:
        if runtime:
            doc["runtime_source"] = "socket"
        # Both locks are held from the report check through the receipt's publication: no run starts in between.
        locks = (contextlib.nullcontext("not_checked") if not apply else
                 _locked(processing, runtime_lock) if runtime is None else
                 _locked(processing, None, runtime_fd=runtime.runtime_fd))
        with locks as lock:
            if apply:
                doc["run_id"], report_sha = (_report(report, processing, now, reports_fd=runtime.reports_fd)
                                              if runtime else _report(report, processing, now))
                directory = _receipt_dir(receipt, project)
            try:
                with snapshot_ro(processing / "ledger.sqlite") as db:
                    db.row_factory = sqlite3.Row
                    chosen, other = candidates(_Snapshot(db), code, ocr_enabled=ocr_enabled)
            except LedgerBusy:
                raise Refused(3, "LEDGER_BUSY") from None
            except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as error:
                raise Refused(2, "LEDGER_UNREADABLE " + ("missing" if "database_missing" in str(error) else "error")) from None
            selected = chosen[:limit] if limit else chosen
            doc.update(eligible=len(chosen), held_by_other_code=other, runtime_lock=lock,
                       items=[{"sha256_prefix": s[:12], "attempts": max(n for _, n in a)} for s, a in selected])
            if apply and selected:
                doc["receipt_file"] = (_commit(processing, selected, code, directory, report_sha, now, runtime_source="socket")
                                           if runtime else _commit(processing, selected, code, directory, report_sha, now))
                doc["released"] = len(selected)
    return doc


def release_main(argv):
    parser = argparse.ArgumentParser(prog="records holds release", description=(
        "Reset the attempt counter of held EXTRACT_ERROR or EXTRACT_TIMEOUT documents so the next run retries "
        "them, or resolve the alert of an EXTRACT_NOT_ACCEPTED document refused only as ocr_receipt_unverified, "
        "source_acceptance_limit, invalid_evidence_size, installed_pdf_reparse_timeout, "
        "installed_workbook_reparse_timeout, unsupported_complete_parser, aggregate_evidence_bound, "
        "child_member_not_preserved or unlisted (no reason on record), or of a "
        "WORKBOOK_POLICY_REQUIRED workbook once the stage plan loads --workbook-policy. "
        "Dry run unless --apply. Never deletes, moves or re-extracts."))
    parser.add_argument("--project", required=True, help="records project (processing-v1/ledger.sqlite)")
    parser.add_argument("--code", required=True,
                        help="EXTRACT_ERROR, EXTRACT_TIMEOUT, WORKBOOK_POLICY_REQUIRED or EXTRACT_NOT_ACCEPTED "
                             "(ocr_receipt_unverified, source_acceptance_limit, invalid_evidence_size, "
                             "installed_pdf_reparse_timeout, installed_workbook_reparse_timeout, "
                             "unsupported_complete_parser, "
                             "aggregate_evidence_bound, child_member_not_preserved or unlisted only); "
                             "workbook_package_bound, "
                             "workbook_row_bound or workbook_output_bound after a workbook limit changes; "
                             "decoder_unavailable_or_failed or extraction_error after the native reader or its "
                             "libraries change")
    parser.add_argument("--apply", action="store_true",
                        help="write; needs --max, --receipt, --report and one runtime source")
    parser.add_argument("--max", type=int, help=f"release at most N documents (1..{MAX_PER_CALL})")
    parser.add_argument("--receipt", help="owner-only receipt directory outside the project")
    parser.add_argument("--report", help="the newest run's run report, younger than 24 h")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--runtime-socket", help="one-use live host directory handoff socket")
    source.add_argument("--runtime-lock", help="the wrapper's RUNTIME_DIR/run-records.lock (path source; "
                        "held from the report check to the receipt)")
    parser.add_argument("--json", action="store_true", help="print one records-holds-release-v1 document")
    parser.add_argument("--ocr-enabled", action="store_true",
                        help="the stage plan runs OCR: an alert held only for the missing OCR runtime no longer holds")
    args = parser.parse_args(argv)
    try:
        doc = release(args.project, args.code, apply=args.apply, limit=args.max, receipt=args.receipt,
                      report=args.report, runtime_lock=args.runtime_lock, runtime_socket=args.runtime_socket,
                      ocr_enabled=args.ocr_enabled)
    except Refused as error:
        print(error.args[1], file=sys.stderr)
        return error.args[0]
    lines = ["sha256_prefix code attempts"] + [f"{i['sha256_prefix']} {args.code} {i['attempts']}" for i in doc["items"]]
    lines.append(f"eligible {doc['eligible']} selected {len(doc['items'])} held_by_other_code {doc['held_by_other_code']}")
    lines.append(f"RELEASED {doc['released']} receipt {doc['receipt_file']} run {doc['run_id']} runtime_lock "
                 f"{doc['runtime_lock']}; the next run retries them" if args.apply else
                 "DRY_RUN nothing changed (apply: --apply --max N --receipt DIR --report RUN-REPORT "
                 "--runtime-lock RUNTIME_DIR/run-records.lock)")
    if args.runtime_socket is not None:
        lines.append("runtime_source socket")
    print(json.dumps(doc, indent=1, sort_keys=True) if args.json else "\n".join(lines))
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ["release"]:
        return release_main(argv[1:])
    parser = argparse.ArgumentParser(prog="records holds", description=(
        "Read-only list of held extract documents. `records holds release --help`: reset retryable holds."))
    parser.add_argument("--project", required=True, help="records project (reads processing-v1/ledger.sqlite)")
    parser.add_argument("--report", help="run report: compare with its needs_g (default: newest run outcome list)")
    parser.add_argument("--code", help="list only items with this code (counts stay complete)")
    parser.add_argument("--json", action="store_true", help="print one records-holds-v1 document")
    parser.add_argument("--routes", action="store_true", help="name the clearing route (R1, R2, R2s, R3, R4, R5 or "
                        "unavailable) and its next step for each PRESERVE_PENDING original; needs --mail-history")
    parser.add_argument("--mail-history", help="mail-history root whose objects/ is read (never written) for --routes")
    args = parser.parse_args(argv)
    if args.routes != (args.mail_history is not None):
        print("ROUTES_OPTIONS (--routes and --mail-history go together)", file=sys.stderr)
        return 2
    try:
        doc = build(args.project, args.report, args.code, routes=args.routes, mail_history=args.mail_history)
    except Unreadable as error:
        print(f"LEDGER_UNREADABLE {error.args[0]}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(doc, indent=1, sort_keys=True))
        for line in findings(doc):
            print(line, file=sys.stderr)
    else:
        print("\n".join(render(doc)))
    return 0
