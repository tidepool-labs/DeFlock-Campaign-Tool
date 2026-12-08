"""Record receipt metadata as go-live evidence, not authorization to act."""

import argparse
import ctypes
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
from uuid import uuid4

from . import golive_evidence, golive_gate, rehearsal_receipt


class EvidenceDuplicate(ValueError):
    """The filename or the full source/stage/kind identity already exists."""

    def __init__(self):
        super().__init__("EVIDENCE_DUPLICATE")


def _read_receipt(path, *, max_bytes=None):
    # Parse and hash the same byte snapshot (including whitespace and newlines).
    path = Path(path)
    with golive_gate._parent_fd(path) as (parent, name):
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("receipt is not a regular file")
            raw = stream.read() if max_bytes is None else stream.read(max_bytes + 1)
    if max_bytes is not None and len(raw) > max_bytes:
        raise ValueError(f"receipt exceeds {max_bytes} bytes")
    try:
        receipt = json.loads(raw.decode("utf-8"), object_pairs_hook=golive_evidence._unique_object)
    except (ValueError, RecursionError):
        raise ValueError("invalid receipt JSON") from None
    return receipt, hashlib.sha256(raw).hexdigest(), path.name


def _record(stage, kind, passed, now, engine, schema, digest, name, actor, codes):
    record = dict(schema="records-golive-evidence-v1", stage=stage, kind=kind,
                  result="pass" if passed else "fail", recorded_at=rehearsal_receipt._stamp(now),
                  engine=engine.lower() if engine is not None else None,
                  source=dict(schema=schema, sha256=digest, name=name), actor=actor, codes=codes)
    golive_evidence.validate(record)
    return record


def from_rehearsal(path, stage, now):
    """Requalify a rehearsal receipt and bind evidence to a declared stage.

    If stage is omitted (None), only a single distinct declared stage is unambiguous.
    """
    return _rehearsal_row(_read_receipt(path), stage, now)


def _rehearsal_row(snapshot, stage, now):
    receipt, digest, name = snapshot
    # qualify() performs the same validation as read(), on the hashed snapshot.
    qualified, codes = rehearsal_receipt.qualify(receipt, now=now)
    if stage is None:
        stages = list(dict.fromkeys(receipt["stages"]))
        if len(stages) != 1:
            raise ValueError("--stage is required unless the rehearsal declares one stage")
        stage = stages[0]
    if stage not in receipt["stages"]:
        raise ValueError("stage is not declared in the rehearsal receipt")
    # This adapter has no trusted target-engine context with which to clear a
    # previously recorded failure. Add contextual failures at the new clock.
    codes = [code for code in rehearsal_receipt._CODES
             if code in codes or code in receipt["qualify_codes"]]
    return _record(stage, "rehearsal", qualified and receipt["qualified"], now, receipt["engine"],
                   rehearsal_receipt.SCHEMA, digest, name, "rehearsal", codes)


def from_gate(path, now):
    """Project a consistent gate receipt into one record per distinct stage."""
    return _gate_rows(_read_receipt(path), now)


def _gate_rows(snapshot, now):
    receipt, digest, name = snapshot
    if (not isinstance(receipt, dict)
            or receipt.keys() != {"schema", "gate_id", "stages", "evaluated_at", "verdict", "checks", "inputs"}
            or receipt["schema"] != golive_gate.RECEIPT_SCHEMA
            or not isinstance(receipt["gate_id"], str)
            or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", receipt["gate_id"])
            or not isinstance(receipt["stages"], list) or not receipt["stages"]
            or any(not isinstance(stage, str) for stage in receipt["stages"])
            or not isinstance(receipt["checks"], list) or not receipt["checks"]
            or not isinstance(receipt["inputs"], dict)):
        raise ValueError("invalid gate receipt")
    stamp = receipt["evaluated_at"]
    # The gate evaluator emits UTC ISO format, including +00:00 and optional fractions.
    if (not isinstance(stamp, str)
            or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)", stamp)):
        raise ValueError("invalid gate timestamp")
    evaluated_at = datetime.fromisoformat(stamp)
    if evaluated_at > rehearsal_receipt._utc(now):
        raise ValueError("gate timestamp is in the future")
    for key, pin in receipt["inputs"].items():
        if not key.strip() or "=" in key or not isinstance(pin, str) or not re.fullmatch(r"[0-9a-f]{64}", pin):
            raise ValueError("invalid gate input digest")
    failed_codes = []
    for check in receipt["checks"]:
        if (not isinstance(check, dict) or check.keys() != {"type", "label", "state", "code"}
                or any(not isinstance(check[key], str) or not check[key].strip() for key in ("type", "label"))
                or check["state"] not in ("pass", "fail", "unknown")
                or not isinstance(check["code"], str)
                or not re.fullmatch(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*", check["code"])):
            raise ValueError("invalid gate check")
        if check["state"] != "pass":
            failed_codes.append(check["code"])
    passed = not failed_codes
    if receipt["verdict"] != ("GO" if passed else "NO-GO"):
        raise ValueError("inconsistent gate verdict")
    codes = list(dict.fromkeys(failed_codes))
    if len(codes) > 20:
        codes = codes[:19] + ["CODES_TRUNCATED"]
    return [_record(stage, "gate", passed, evaluated_at, None, golive_gate.RECEIPT_SCHEMA,
                    digest, name, "operator", codes.copy())
            for stage in dict.fromkeys(receipt["stages"])]


def live_row(stage, code, schema, digest, name, now):
    """One validated live row for a go-live check that read the file ``name`` (bytes hashing to ``digest``).

    It is a pass only when the check's ``code`` is None; otherwise it is a fail
    carrying that one code. ``golive_record live`` accepts it unchanged.
    """
    return _record(stage, "live", code is None, now, None, schema, digest, name, "pipeline",
                   [] if code is None else [code])


_MAX_LIVE_ROWS = 28  # one row per catalogue stage at most

# A limitation code names what a passing check cannot prove; it is not a failure. Stage A3 (the loopback
# console) passes only with CONSOLE_LOOPBACK_ONLY (golive_adapt_console): Access and phone login are A4's proof.
PASS_LIMITATIONS = {"A3": frozenset({"CONSOLE_LOOPBACK_ONLY"})}


def from_live(path, now):
    """Return the live rows of one adapter ``--json`` array, validated together.

    The adapters (for example golive_adapt_facts, golive_adapt_gaps) already
    bind each row to the output file they read; this only checks the rows and
    refuses anything that is not plainly live evidence. Nothing is returned
    unless every row is valid, so a bad row never leaves a partial record.
    """
    rows, _digest, _name = _read_receipt(path)
    if not isinstance(rows, list) or not rows:
        raise ValueError("live input must be a non-empty JSON array of evidence rows")
    if len(rows) > _MAX_LIVE_ROWS:
        raise ValueError(f"live input has more than {_MAX_LIVE_ROWS} rows")
    stages = set()
    for row in rows:
        golive_evidence.validate(row)
        # Rehearsal and gate evidence must come from their receipts, never
        # from a hand-written array passed through the live path.
        if row["kind"] != "live":
            raise ValueError("live input row is not kind live")
        if row["actor"] == "rehearsal":
            raise ValueError("live input row has a rehearsal actor")
        if datetime.fromisoformat(row["recorded_at"].replace("Z", "+00:00")) > rehearsal_receipt._utc(now):
            raise ValueError("live input row is future-dated")
        if row["result"] == "pass" and set(row["codes"]) - PASS_LIMITATIONS.get(row["stage"], frozenset()):
            raise ValueError("live input pass row carries failure codes")
        if row["stage"] in stages:
            raise ValueError("live input names a stage twice")
        stages.add(row["stage"])
        # The writer's own size limit, checked here for every row (selected
        # by --stage or not) so a later oversized row cannot fail after an
        # earlier row was already written.
        _payload(row)
    return rows


SITE_SCHEMA = "records-site-page-check-v1"
SITE_WITHDRAWN = "SITE_RELEASE_WITHDRAWN"


def _identity(record):
    # A stage 17b page capture is bound to the served release named in its
    # file (site-check-<release sha>.tsv). Identical page statuses captured
    # from a different release are different evidence, not a replay.
    if record["source"]["schema"] == SITE_SCHEMA:
        return record["source"]["sha256"], record["source"]["name"], record["stage"], record["kind"]
    return record["source"]["sha256"], record["stage"], record["kind"]


def _is_withdrawal(record):
    """A stage 17b fail that withdraws one misattributed site capture."""
    return (record["stage"] == "17b" and record["kind"] == "live" and record["source"]["schema"] == SITE_SCHEMA
            and record["result"] == "fail" and record["codes"] == [SITE_WITHDRAWN])


def _covered(old, record):
    """True when ``old`` already covers ``record`` (a replay to refuse).

    One record per source, stage and kind, with ONE append-only recovery for
    live evidence: a single later pass may follow a fail on the same source
    (for example a join first run for the wrong queue id or revision on the
    same verified export). The fail stays on record and the newest row is the
    pass. Nothing follows a pass, a second fail is not recorded, and a pass
    that is not newer than the recorded fail is refused (run the check again).

    The one exception after a pass is a stage 17b withdrawal: a single newer
    SITE_RELEASE_WITHDRAWN fail on the same capture and release name. Only an
    earlier withdrawal covers it; the withdrawn pass still covers a replay.
    """
    if _identity(old) != _identity(record):
        return False
    if _is_withdrawal(record):
        return _is_withdrawal(old) or (old["result"] == "pass" and record["recorded_at"] <= old["recorded_at"])
    return not (record["kind"] == "live" and old["result"] == "fail" and record["result"] == "pass"
                and record["recorded_at"] > old["recorded_at"])


def _rename_new(dir_fd, scratch, name):
    # Linux RENAME_NOREPLACE, as used by the rehearsal receipt writer. A plain
    # rename would clobber an existing filename even with our advisory lock.
    rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if rename is None:
        raise OSError("atomic no-clobber evidence publication unavailable")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(dir_fd, os.fsencode(scratch), dir_fd, os.fsencode(name), 1):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), name)


def _payload(record):
    """Return the exact bytes append() writes, refusing a record over 64 KiB."""
    golive_evidence.validate(record)
    payload = (json.dumps(record, sort_keys=True) + "\n").encode("utf-8")
    if len(payload) > golive_evidence._MAX_SIZE:
        raise ValueError("evidence file exceeds 64 KiB")
    return payload


def append(record, evidence_dir):
    """Append a private JSON record to an existing directory; return its Path."""
    payload = _payload(record)
    name = golive_evidence._filename(record)
    directory = Path(evidence_dir)
    dir_fd = golive_evidence._open_directory(directory)
    try:
        # Serialize full-digest deduplication with other recorder invocations,
        # including duplicates whose timestamps give them different filenames.
        fcntl.flock(dir_fd, fcntl.LOCK_EX)
        count = 0
        latest_site = None
        with os.scandir(dir_fd) as entries:
            for count, entry in enumerate(entries, start=1):
                if entry.name == name:
                    raise EvidenceDuplicate()
                if count > golive_evidence._MAX_FILES:
                    raise ValueError("evidence directory is full")
                if entry.name.endswith(".json"):
                    old = golive_evidence._read_at(dir_fd, entry.name)
                    if _covered(old, record):
                        raise EvidenceDuplicate()
                    if old["stage"] == "17b" and old["kind"] == "live" and (
                            latest_site is None or entry.name > golive_evidence._filename(latest_site)):
                        latest_site = old
        # At capacity, the last entry can still be a duplicate; only new rows need a slot.
        if count >= golive_evidence._MAX_FILES:
            raise ValueError("evidence directory is full")
        # A withdrawal may only retract the capture the ledger currently
        # reads for 17b, and only a pass recorded before it. Withdrawing an
        # older row would hide a newer correct capture behind a fail.
        if _is_withdrawal(record) and (
                latest_site is None or latest_site["result"] != "pass"
                or _identity(latest_site) != _identity(record)
                or latest_site["recorded_at"] >= record["recorded_at"]):
            raise ValueError("WITHDRAWAL_TARGET_NOT_LATEST_PASS")
        scratch = f".golive-{uuid4().hex}.tmp"
        fd = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dir_fd)
        try:
            with os.fdopen(fd, "wb") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                _rename_new(dir_fd, scratch, name)
            except FileExistsError:
                raise EvidenceDuplicate() from None
        finally:
            try:
                os.unlink(scratch, dir_fd=dir_fd)
            except FileNotFoundError:
                pass
    finally:
        os.close(dir_fd)
    return directory / name


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("kind", choices=("rehearsal", "gate", "live"))
    parser.add_argument("receipt", type=Path, help="receipt file, or for live an adapter --json output file")
    parser.add_argument("--evidence", required=True, type=Path, help="existing evidence directory")
    parser.add_argument("--stage", help="select a declared stage (required for multi-stage rehearsals and live inputs)")
    args = parser.parse_args(argv)
    now = datetime.now(timezone.utc)
    try:
        if args.kind == "rehearsal":
            records = [from_rehearsal(args.receipt, args.stage, now)]
        else:
            records = from_gate(args.receipt, now) if args.kind == "gate" else from_live(args.receipt, now)
            if args.stage is not None:
                records = [record for record in records if record["stage"] == args.stage]
                if not records:
                    raise ValueError("stage is not declared in the "
                                     + ("gate receipt" if args.kind == "gate" else "live input"))
            elif args.kind == "live" and len(records) > 1:
                # An adapter array naming several stages is recorded one stage per
                # invocation: a stray fail row for another stage (A2/20, 18/3) must
                # never be appended by omission. Refused before the first write.
                raise ValueError("--stage is required: live input names stages "
                                 + ", ".join(record["stage"] for record in records))
        for record in records:
            print(append(record, args.evidence).name)
    except (ValueError, OSError) as exc:
        message = (exc.strerror or "filesystem refusal") if isinstance(exc, OSError) else str(exc)
        print(f"golive_record: {message}", file=sys.stderr)
        return 2
    return int(any(record["result"] == "fail" for record in records))


if __name__ == "__main__":
    raise SystemExit(main())
