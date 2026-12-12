"""Attended repair of one conflicted, formerly flagged, single-page analysis input.

Installed separately from the engine. Neither automatic replay nor its conflict
policy changes. The operator supplies two independently checked manifest pins.
"""
import argparse
import contextlib
import csv
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import socket
import stat
import tempfile


class Refused(Exception):
    pass


def need(ok, code):
    if not ok:
        raise Refused(code)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def private(path, directory=False):
    st = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    need(path.resolve(strict=True) == path and kind(st.st_mode)
         and st.st_uid == os.getuid() and not st.st_mode & 0o077, "UNSAFE_PATH")
    return path


def read(path, pin=...):
    private(path)
    need(path.stat().st_size <= 64 << 20, "OVERSIZE")
    data = path.read_bytes()
    need(pin is ... or sha(data) == pin, "DIGEST_MISMATCH")
    return data


def rows(data):
    return csv.DictReader(io.StringIO(data.decode("utf-8"), newline=""))


@contextlib.contextmanager
def locked(area, review):
    # Same order as run-analysis.sh -> flock_review.locked. Never retire a stale lock.
    with private(area / "analysis.lock").open("rb") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        marker = private(review / ".review", True) / "LOCK"
        with marker.open("x") as owned:
            try:
                owned.write(f"{os.getpid()} {socket.gethostname()}\n")
                owned.flush()
                yield
            finally:
                if os.path.samestat(os.fstat(owned.fileno()), marker.lstat()):
                    marker.unlink()


def sync_dir(folder):
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def save(area, path, data, *, preimage=None):
    # Stage away from the watched input list. Create backups without clobbering.
    fd, tmp = tempfile.mkstemp(dir=area)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if preimage is None:
            os.link(tmp, path)
        else:
            read(path, preimage)
            os.replace(tmp, path)
        sync_dir(path.parent)
        read(path, sha(data))
    finally:
        Path(tmp).unlink(missing_ok=True)


def correction(args, area):
    """Bind the before and after images to one complete page in the current sealed export."""
    folder = private(args.console, True)
    current = folder.parent.parent / "current"
    need(folder.parent.name == "exports" and current.resolve(strict=True) == folder, "OLD_EXPORT")
    head = json.loads(read(folder / "EXPORT.json", args.console_sha256))
    run = head["run_id"]
    need(head["schema"] == "records-console-export-v1" and re.fullmatch(r"run_[0-9]{8}T[0-9]{6}Z_[a-f0-9]{8}", run)
         and folder.name.endswith("-" + run), "CONSOLE_EXPORT")
    key = "console-model/ocr-pages.json"
    model = json.loads(read(folder / key, head["files"][key]))
    need(model["schema"] == "records-console-model-v1" and model["state"] == "ok"
         and model["source_project_id"] == head["source_project_id"] and model["truncated"] is False, "OCR_MODEL")
    page, = [p for p in model["rows"] if p["original_sha256"] == args.original]
    need(page["id"] == args.original + "-1" and type(page["page_no"]) is int
         and page["page_no"] == 1 and page["state"] == "corrected"
         and page["text_truncated"] is False and page["text_code"] is None, "NOT_CORRECTED")
    models = (page["corrector_model"], page["verifier_model"])
    need(all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,47}", m) for m in models)
         and models[0].lower() != models[1].lower(), "INDEPENDENT_CHECK_REQUIRED")
    old, new = page["text"], page["corrected_text"]
    need(old != new and len(new) <= 20000 and all(
        text.strip() and "\x00" not in text and not re.search(r"^\s*\[\[PAGE\b", text, re.M)
        for text in (old, new)), "BAD_PAGE")
    before = ("[[PAGE 1 FLAGGED]]\n" + old + "\n").encode()
    after = ("[[PAGE 1]]\n" + new + "\n").encode()

    retained = private(area / "runs" / run, True)
    manifest = json.loads(read(retained / "EXPORT.json", args.analysis_sha256))
    need(manifest["schema"] == "records-analysis-export-v1" and manifest["run_id"] == run
         and manifest["analysis_ready"] == "present", "ANALYSIS_EXPORT")
    listed = manifest["files"]
    key = "texts/" + args.original + ".txt"
    need(read(retained / key, listed[key]) == after, "OTHER_TEXT")
    record, = [r for r in rows(read(retained / "TEXTS.csv", listed["TEXTS.csv"])) if r["original_sha256"] == args.original]
    need(record["pages"] == "1" and record["state"] == "exported" and record["text_sha256"] == sha(after)
         and record.get("page_flags", "{}") == "{}", "OTHER_RECORD")
    return run, record, before, after


def apply(args, area, target):
    run, record, before, after = correction(args, area)
    agency = record["agency_id"]
    profile = json.loads(read(args.root / "profiles" / (args.slug + ".json")))
    need(agency and profile["schema"] == "records-review-profile-v1" and profile["slug"] == args.slug
         and profile["records_agency_id"] == agency, "OTHER_AGENCY")
    history = reversed(read(area / "analysis-ledger.jsonl").splitlines())
    last = next(e for e in map(json.loads, history) if e["kind"] == "sync" and e.get("agency_id") == agency)
    need(last["run_id"] == run and last["slug"] == args.slug and last["outcome"] == "TEXT_CONFLICT", "NO_CONFLICT")
    source, = [r for r in rows(read(target.parent / "MANIFEST.csv")) if r["orig_sha256"] == args.original]
    need(source["file"] == target.name, "OTHER_INPUT")
    prior = [r for r in rows(read(target.parent.parent / "SOURCES.csv")) if r["original_sha256"] == args.original]
    need(prior and all(r["request_id"] == record["request_id"] and r["pages"] == "1" and r["run_id"] < run
                       and r["text_sha256"] == sha(before) for r in prior), "OTHER_SOURCE")
    need(read(target) == before, "INPUT_DRIFT")
    backup = {"schema": "ocr-input-backup-v1", "slug": args.slug, "original": args.original, "run_id": run,
              "console": args.console_sha256, "analysis": args.analysis_sha256,
              "before": sha(before), "after": sha(after), "text": before.decode()}
    data = json.dumps(backup, sort_keys=True).encode()
    receipt = sha(data)
    path = area / ("ocr-backup-" + receipt + ".json")
    if path.exists():
        read(path, receipt)
    else:
        save(area, path, data)
    need((args.console.parent.parent / "current").resolve(strict=True) == args.console, "OLD_EXPORT")
    save(area, target, after, preimage=backup["before"])
    return receipt, backup


def restore(args, area, target):
    need(re.fullmatch("[0-9a-f]{64}", args.undo), "BAD_RECEIPT")
    backup = json.loads(read(area / ("ocr-backup-" + args.undo + ".json"), args.undo))
    data = backup["text"].encode()
    need(backup["schema"] == "ocr-input-backup-v1" and backup["slug"] == args.slug
         and backup["original"] == args.original and sha(data) == backup["before"], "BAD_RECEIPT")
    save(area, target, data, preimage=backup["after"])
    return args.undo, backup


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", type=Path, required=True, help="private analysis root, absolute")
    p.add_argument("--slug", required=True)
    p.add_argument("--original", required=True, help="original document SHA-256")
    p.add_argument("--console", type=Path, help="absolute sealed console export directory")
    p.add_argument("--console-sha256")
    p.add_argument("--analysis-sha256")
    p.add_argument("--undo", help="restore only the matching replacement, using the backup receipt SHA-256")
    args = p.parse_args()
    os.umask(0o077)
    try:
        need(re.fullmatch("[a-z0-9]+(-[a-z0-9]+)*", args.slug)
             and re.fullmatch("[0-9a-f]{64}", args.original), "BAD_TARGET")
        pins = (args.console, args.console_sha256, args.analysis_sha256)
        need(not any(pins) if args.undo else all(pins), "BAD_ARGUMENTS")
        root = private(args.root, True)
        need(not any((root / name).exists() for name in ("LAW.csv", "ledger.sqlite", "processing-v1/ledger.sqlite"))
             and not any(root.glob("agencies/*/FACTS.csv")), "ROOT_REFUSED")
        area = private(root / ".analysis", True)
        review = private(root / "agencies" / args.slug / "review", True)
        target = private(review / "inputs" / "records", True) / (args.original + ".txt")
        with locked(area, review):
            receipt, backup = (restore if args.undo else apply)(args, area, target)
        print(json.dumps({"state": "RESTORED" if args.undo else "REPLACED", "receipt": receipt,
                          **{k: backup[k] for k in ("before", "after", "run_id")}}))
        return 0
    except (Refused, OSError, KeyError, ValueError, TypeError, AttributeError, StopIteration, csv.Error) as exc:
        print("REFUSED_OR_INTERRUPTED", str(exc) if isinstance(exc, Refused) else type(exc).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
