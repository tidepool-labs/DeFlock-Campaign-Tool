"""Read-only export of hash-bound record text per settled run (DFGL-06A, container side).

`records analysis-export` copies, per settled `run_*` run, the DFGL-05 analysis-ready manifest,
a locator-marked text copy of each ready record named by its original sha256, TEXTS.csv (with
the received item's received_at and source) and a hashed EXPORT.json, as folders or a
deterministic tar on stdout. It never copies originals, mail or approvals and never writes in the
project. Text derivatives are review-required; the export is not a review. See
docs/RECORDS-ANALYSIS-LANE.md.
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import sys
import tarfile

from .. import __version__
from . import ocr_review, workbook_rows
from .outcomes import analysis_ready as ar
from .outcomes import received_items as ri
from .run_stages import LedgerBusy, snapshot_ro

SCHEMA = "records-analysis-export-v1"
RUN = re.compile(r"run_[0-9]{8}T[0-9]{6}Z_[0-9a-f]{8}")
READY_STATES = ("text_reviewed", "ocr_flagged")  # OCR text not yet visually checked and not flaggable is TEXT_NOT_READY
COLUMNS = ("original_sha256", "agency_id", "request_id", "pages", "text_sha256", "state", "received_at",
           "received_at_source")
FLAG = "read_with_flag"
FLAG_COLUMNS = COLUMNS + ("page_flags",)  # only in a run export that holds at least one flagged record
PAGE_HEADER = re.compile(r"\[\[PAGE ([1-9][0-9]{0,8})( FLAGGED)?\]\]")
POSITION = r"[1-9][0-9]{0,8}"
SHEET_NAME = r'"(?:[^"\\\x00-\x1f]|\\(?:["\\/bfnrt]|u[0-9a-f]{4}))+"'
ROW_MARKER = rf"\[\[(?:LINE {POSITION}|RECORD {POSITION}|SHEET {SHEET_NAME} ROW {POSITION})\]\]"
ROW_HEADER = re.compile(ROW_MARKER)
ROW_PREFIXES = (b"[[LINE ", b"[[RECORD ", b"[[SHEET ")
ROW_KINDS = {"text_line", "csv_header", "csv_row", "workbook_sheet", "workbook_row", workbook_rows.BLOCK}


class Refusal(Exception):
    def __init__(self, code, status=2):
        super().__init__(code)
        self.code, self.status = code, status


def flag_json(pages):
    """Canonical compact page_flags value: {"1":"read_with_flag",...} in numeric page order."""
    return json.dumps({str(n): FLAG for n in sorted(pages)}, separators=(",", ":"))


def flagged_headers(text):
    """The pages whose PAGE header line carries the FLAGGED decoration, in a decoded text."""
    found = (PAGE_HEADER.fullmatch(line) for line in text.split("\n"))
    return {int(m.group(1)) for m in found if m and m.group(2)}


def annotation_only(old, new):
    """True when two texts differ only in the FLAGGED token of whole PAGE header lines (never prose, never a count or order)."""
    try:
        old_lines, new_lines = old.decode("utf-8").split("\n"), new.decode("utf-8").split("\n")
    except UnicodeDecodeError:
        return False
    if len(old_lines) != len(new_lines):
        return False
    for was, now in zip(old_lines, new_lines):
        if was != now:
            a, b = PAGE_HEADER.fullmatch(was), PAGE_HEADER.fullmatch(now)
            if not (a and b and a.group(1) == b.group(1)):
                return False
    return True


def unflagged(text):
    """The text with the FLAGGED token removed from whole PAGE header lines only."""
    return "\n".join(PAGE_HEADER.sub(lambda m: "[[PAGE %s]]" % m.group(1), line) if PAGE_HEADER.fullmatch(line) else line
                     for line in text.split("\n"))


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _raw(directory, name):
    """Bounded no-follow regular-file bytes; None when absent."""
    if directory is None:
        return None
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise Refusal("EXPORT_UNSAFE_PATH")
        data = handle.read(ar.MAX_BYTES + 1)
    if len(data) > ar.MAX_BYTES:
        raise Refusal("EXPORT_INPUT_TOO_LARGE")
    return data


def _json(data):
    try:
        value = json.loads(data) if data is not None else None
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _valid(manifest, run):
    if not manifest or manifest.get("schema") != ar.SCHEMA or manifest.get("run_id") != run:
        return False
    agencies = manifest.get("agencies")
    return isinstance(agencies, list) and all(
        isinstance(a, dict) and isinstance(a.get("agency_id"), str) and isinstance(a.get("records"), list)
        and all(isinstance(r, dict) and isinstance(r.get("sha256"), str) and ar.HASH.fullmatch(r["sha256"])
                and isinstance(r.get("text_state"), str) for r in a["records"]) for a in agencies)


def _flagged_pages(db, processing, digest, strict):
    """-> the set of this record's pages that may be read only with a flag, or None when the record may not be exported.

    Every current review-required OCR page goes through ocr_review.page_use_allowed against the read-only snapshot and the
    exact review bindings. A rejected page, a broken review chain or an unreadable review file denies the record, and so does
    a page whose earlier decision or model correction no longer binds (changed confidence or derivative); a stale model
    correction denies it even when the new confidence is 80 or more (AGE-2758). A page that was
    never reviewed and is under 80 or has no confidence denies it when the manifest claims `ocr_flagged` (strict); a
    `text_reviewed` manifest from the same outputs run keeps its own claim for such a page, as before this policy was wired.
    """
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='page_state'").fetchone():
        return set()  # an older ledger without page rows has nothing to review
    reviews = processing.parent / "ocr-review-v1" / "reviews.jsonl"
    flagged = set()
    try:
        corrected = {(r["original_sha256"], r["page_no"]) for r in ocr_review.read_corrections(reviews)}  # AGE-2758
        decided = corrected | {(r["original_sha256"], r["page_no"]) for r in ocr_review.read_reviews(reviews)}
        for page in ocr_review.pages(db):
            if page["original_sha256"] != digest:
                continue
            allowed, reason = ocr_review.page_use_allowed(page, reviews)
            if allowed:
                if reason == "read_with_flag":
                    if (digest, page["page_no"]) in corrected:
                        return None  # a correction that no longer binds: never fall back to the new OCR text
                    flagged.add(page["page_no"])
            elif reason == "review_rejected" or strict or (digest, page["page_no"]) in decided:
                return None
    except (ValueError, OSError, sqlite3.Error):
        return None
    return flagged


def _corrected_pages(db, processing, digest):
    """-> {page: model-corrected text} for this record's pages with a verified correction bound to the current page
    (AGE-2758), or None when the corrections cannot be read (the record is then not exported)."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='page_state'").fetchone():
        return {}
    reviews = processing.parent / "ocr-review-v1" / "reviews.jsonl"
    try:
        found = {}
        for page in ocr_review.pages(db):
            if page["original_sha256"] == digest and ocr_review.page_use_allowed(page, reviews) == (True, "model_corrected"):
                found[page["page_no"]] = ocr_review.corrected_text(page, reviews)
        return found
    except (ValueError, OSError, sqlite3.Error):
        return None


def _row_blocks(units):
    """Render one homogeneous extraction in ordinal order; refuse unknown, mixed or ambiguous locators."""
    def positive(n):
        return type(n) is int and 0 < n <= 999_999_999

    family, blocks, seen, size = None, [], set(), 0
    compact = any(u["kind"] == workbook_rows.BLOCK for u in units)
    if compact:
        units = _compact_rows(units)
    for unit in units:
        kind, loc, text = unit["kind"], unit["locator"], unit["text"]
        if unit["page"] is not None:
            return None
        if kind == "text_line" and set(loc) == {"line"} and positive(loc["line"]):
            shape, label = "text", f'LINE {loc["line"]}'
        elif (kind in {"csv_header", "csv_row"} and set(loc) == {"record", "line_start", "line_end"}
              and all(positive(n) for n in loc.values()) and loc["line_start"] <= loc["line_end"]
              and (kind == "csv_header") == (loc["record"] == 1)):
            shape, label = "csv", f'RECORD {loc["record"]}'
        elif (kind in {"workbook_sheet", "workbook_row"} and isinstance(loc.get("sheet"), str) and loc["sheet"]):
            shape, label = "workbook", None
            if kind == "workbook_row" and set(loc) == {"sheet", "row"} and positive(loc["row"]):
                label = f'SHEET {json.dumps(loc["sheet"])} ROW {loc["row"]}'
            elif kind != "workbook_sheet" or set(loc) != {"sheet"} or text:
                return None
        else:
            return None
        if (family is not None and family != shape) or label in seen:
            return None
        family = shape
        if label is None:  # empty workbook sheet metadata, not a text row
            continue
        seen.add(label)
        # An original can contain a line that looks exactly like a header. Keep it as prose, not a second citation.
        text = "\n".join(" " + line if ROW_HEADER.fullmatch(line) or PAGE_HEADER.fullmatch(line) else line
                         for line in text.split("\n"))
        block = f"[[{label}]]\n{text}\n".encode("utf-8")
        size += len(block)
        if size > ar.MAX_BYTES:  # the same member bound used by analysis-sync and export readback
            if compact:
                raise Refusal("EXPORT_TEXT_TOO_LARGE")
            return None
        blocks.append(block)
    return b"".join(blocks) if blocks else None


def row_places(data):
    """-> the citation words of every locator of one row/line text in text order (`sheet "x" row 5`, `record 2`, `line 9`);
    [] when the bytes are not such a text. A fact's page n is the n-th of them: the facts inventory splits at these headers.
    It reads with universal newlines, so a text where a bare CR makes one more header for it than for us is [] too."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return []
    lines = text.split("\n")
    seen = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if not ROW_HEADER.fullmatch(lines[0]) or sum(map(bool, map(ROW_HEADER.fullmatch, seen))) != sum(map(bool, map(ROW_HEADER.fullmatch, lines))):
        return []
    places = []
    for line in lines:
        if ROW_HEADER.fullmatch(line):
            kind, rest = line[2:-2].split(" ", 1)
            places.append("sheet %s row %s" % tuple(rest.rsplit(" ROW ", 1)) if kind == "SHEET"
                          else "%s %s" % (kind.lower(), rest))
    return places


def _compact_rows(units):
    sheet, seen, next_row, total = None, set(), 1, 0
    for unit in units:
        loc = unit["locator"]
        if (unit["kind"] == "workbook_sheet" and unit["page"] is None and set(loc) == {"sheet"}
                and isinstance(loc["sheet"], str) and loc["sheet"] and loc["sheet"] not in seen and not unit["text"]):
            sheet, next_row = loc["sheet"], 1
            seen.add(sheet)
            yield unit
        elif (unit["kind"] == workbook_rows.BLOCK and unit["page"] is None and sheet is not None
              and loc.get("sheet") == sheet):
            for row, line in workbook_rows.block_lines(loc, unit["text"]):
                total += 1
                if row != next_row or total > workbook_rows.MAX_ROWS:
                    raise ValueError(workbook_rows.ROW_MISMATCH)
                next_row += 1
                yield dict(page=None, kind="workbook_row", locator={"sheet": sheet, "row": row}, text=line)
        else:
            raise ValueError(workbook_rows.ROW_MISMATCH)


def _prepare(db, processing, digest, state):
    """-> (bytes, pages, flagged page numbers, None) or (None, None, None, not-ready code). Never partial text. A page with a
    verified model correction is exported as the corrected text, never as its OCR text (AGE-2758)."""
    if state not in READY_STATES:
        return None, None, None, "TEXT_NOT_READY"
    try:
        units, diagnostics, _ = ri._current_units(db, processing, digest, locators=True)
    except (ValueError, OSError):
        return None, None, None, "EXTRACTION_UNAVAILABLE"
    if diagnostics == ["page_locator_unavailable"] and state == "text_reviewed":
        try:
            body = _row_blocks(units)
        except Refusal as error:
            return None, None, None, error.code
        except ValueError:
            return None, None, None, "EXTRACTION_UNAVAILABLE"
        if body is not None:
            return body, None, [], None  # no real page count; the existing public evidence gate must stay closed
    units = [u for u in units if u["page"] is not None or u["kind"] != "email_headers"]
    if diagnostics or not units or any(u["page"] is None or u["kind"] in ROW_KINDS for u in units):
        return None, None, None, "EXTRACTION_UNAVAILABLE"
    flagged = _flagged_pages(db, processing, digest, state == "ocr_flagged")
    corrected = _corrected_pages(db, processing, digest) if flagged is not None else None
    if corrected is None:
        return None, None, None, "TEXT_NOT_READY"
    pages = {}
    for unit in sorted(units, key=lambda u: (u["page"], u["ordinal"])):
        pages.setdefault(unit["page"], []).append(unit["text"])
    pages.update({n: [text] for n, text in corrected.items()})
    marks = sorted(n for n in pages if n in flagged)
    body = "".join("[[PAGE %d%s]]\n%s\n" % (n, " FLAGGED" if n in marks else "", "\n".join(texts))
                   for n, texts in sorted(pages.items()))
    return body.encode("utf-8"), len(pages), marks, None


def _text(db, processing, digest, state):
    """-> (bytes, pages, None) or (None, None, not-ready code). Never partial text."""
    data, pages, _, code = _prepare(db, processing, digest, state)
    return data, pages, code


def _run_files(run, outcomes, db, processing):
    """-> (files {relative name: bytes}, analysis_ready, records, exported)."""
    raw = _raw(outcomes, "analysis-ready.json")
    manifest = _json(raw)
    if not _valid(manifest, run):
        raw, manifest = None, None
    files = {}
    rows, exported, flagged_any = [], 0, False
    if manifest is not None:
        files["analysis-ready.json"] = raw
        received = {}
        for item in (_json(_raw(outcomes, "received-items.json")) or {}).get("items", []):
            if isinstance(item, dict):
                received[(item.get("original_sha256"), item.get("agency_id"), item.get("request_id"))] = item
        texts, seen = {}, set()
        for agency in manifest["agencies"]:
            for record in agency["records"]:
                digest, request = record["sha256"], agency.get("request_id")
                if (digest, agency["agency_id"], request) in seen:
                    continue
                seen.add((digest, agency["agency_id"], request))
                if digest not in texts:
                    texts[digest] = _prepare(db, processing, digest, record["text_state"])
                data, pages, marks, code = texts[digest]
                item = received.get((digest, agency["agency_id"], request)) or {}
                if data is not None:
                    files["texts/%s.txt" % digest] = data
                    exported += 1
                    flagged_any = flagged_any or bool(marks)
                rows.append((digest, agency["agency_id"], request or "", "" if pages is None else pages,
                             "" if data is None else _sha(data), code or "exported",
                             item.get("received_at") or "", item.get("received_at_source") or "", flag_json(marks or ())))
        sink = io.StringIO()
        writer = csv.writer(sink, lineterminator="\n")
        writer.writerow(FLAG_COLUMNS if flagged_any else COLUMNS)  # a run with no flagged record keeps the exact legacy bytes
        writer.writerows(sorted(r if flagged_any else r[:-1] for r in rows))
        files["TEXTS.csv"] = sink.getvalue().encode("utf-8")
    summary = {"schema": SCHEMA, "run_id": run, "analysis_ready": "present" if manifest is not None else "missing",
               "engine": __version__, "files": {name: _sha(data) for name, data in sorted(files.items())}}
    files["EXPORT.json"] = (json.dumps(summary, sort_keys=True, indent=2) + "\n").encode()
    return files, summary["analysis_ready"], len(rows), exported


def _build(args):
    project = Path(os.path.abspath(args.project))
    with contextlib.ExitStack() as stack:
        def opened(parent, name):
            try:
                fd = ar._open_dir(parent, name)
            except OSError:
                raise Refusal("EXPORT_UNSAFE_PATH") from None
            if fd is not None:
                stack.callback(os.close, fd)
            return fd

        root = os.open(project, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        stack.callback(os.close, root)
        processing = opened(root, "processing-v1")
        try:
            ledger = os.stat("ledger.sqlite", dir_fd=processing, follow_symlinks=False) if processing is not None else None
        except FileNotFoundError:
            ledger = None
        if ledger is None or not stat.S_ISREG(ledger.st_mode):
            raise Refusal("EXPORT_NO_LEDGER")
        outputs = opened(root, "run-outputs")
        ids = sorted(n for n in os.listdir(outputs) if RUN.fullmatch(n)) if outputs is not None else []
        outcomes = {}

        def folder(run):
            if run not in outcomes:
                outcomes[run] = opened(opened(outputs, run), "outcomes") if outputs is not None else None
            return outcomes[run]

        def settled(run):
            # A run is finished when a later run exists; the newest only once its manifest is written.
            return run != ids[-1] or _raw(folder(run), "analysis-ready.json") is not None

        if args.run:
            if args.run not in ids:
                raise Refusal("EXPORT_RUN_MISSING")
            if not settled(args.run):
                raise Refusal("EXPORT_RUN_UNSETTLED", 3)
            chosen = [args.run]
        else:
            chosen = []
            for run in ids:
                if args.after != "-" and run <= args.after:
                    continue
                if not settled(run) or len(chosen) >= args.max_runs:
                    break
                chosen.append(run)
        built = []
        if chosen:
            with snapshot_ro(project / "processing-v1" / "ledger.sqlite") as db:
                db.row_factory = sqlite3.Row
                for run in chosen:
                    built.append((run, *_run_files(run, folder(run), db, project / "processing-v1")))
        return built


DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _same_node(a, b):
    return (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)


def _overlaps(fd, project):
    """True when the open directory is the project, lies inside it or holds it (checked on the fd itself)."""
    target, node = os.fstat(fd), project
    while True:  # the project and each of its ancestors
        if _same_node(os.stat(node), target):
            return True
        if os.path.dirname(node) == node:
            break
        node = os.path.dirname(node)
    root, held, current = os.stat(project), [], fd
    try:
        while True:  # the directory and each of its ancestors, by ".." from the held fd
            info = os.fstat(current)
            if _same_node(info, root):
                return True
            current = os.open("..", DIR_FLAGS, dir_fd=current)
            held.append(current)
            if _same_node(os.fstat(current), info):
                return False
    finally:
        for descriptor in held:
            os.close(descriptor)


def _open_out(out, project):
    """Hold --out as a directory fd verified outside the project; every missing part is made through that fd."""
    path, missing = os.path.abspath(out), []
    while not os.path.isdir(path):
        path, tail = os.path.split(path)
        missing.append(tail)
    try:
        fd = os.open(os.path.realpath(path) if missing else path, DIR_FLAGS)  # a given --out itself is never followed
    except OSError:
        raise Refusal("EXPORT_UNSAFE_PATH") from None
    try:
        if _overlaps(fd, project):
            raise Refusal("EXPORT_OUT_IN_PROJECT")
        for tail in reversed(missing):
            try:
                os.mkdir(tail, 0o700, dir_fd=fd)
                child = os.open(tail, DIR_FLAGS, dir_fd=fd)
            except OSError:
                raise Refusal("EXPORT_UNSAFE_PATH") from None
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def _identical(base, run, files):
    """True only when base/run is exactly this export: no extra, missing, replaced, relinked or re-moded member."""
    found, folders = {}, set()
    with contextlib.ExitStack() as stack:
        def listing(parent, name, prefix):
            fd = os.open(name, DIR_FLAGS, dir_fd=parent)
            stack.callback(os.close, fd)
            if stat.S_IMODE(os.fstat(fd).st_mode) != 0o700:
                return False
            for entry in os.listdir(fd):
                info = os.stat(entry, dir_fd=fd, follow_symlinks=False)
                member = prefix + entry
                if stat.S_ISDIR(info.st_mode):
                    folders.add(member)
                    if not listing(fd, entry, member + "/"):
                        return False
                elif stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600 and member in files \
                        and info.st_size == len(files[member]):
                    found[member] = _raw(fd, entry)
                else:
                    return False
            return True

        try:
            ok = listing(base, run, "")
        except OSError:
            return False
    return ok and found == files and folders == {n.rpartition("/")[0] for n in files if "/" in n}


def _write(base, run, files):
    """base is a held directory fd; everything is relative to it so a swapped path cannot redirect a write."""
    try:
        os.stat(run, dir_fd=base, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        if not _identical(base, run, files):
            raise Refusal("EXPORT_OUT_EXISTS")
        return  # every member matched byte for byte and mode for mode
    temporary = ".%s.tmp" % run
    try:
        os.stat(temporary, dir_fd=base, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        shutil.rmtree(temporary, dir_fd=base)
    with contextlib.ExitStack() as stack:
        def folder(parent, name):
            os.mkdir(name, 0o700, dir_fd=parent)
            fd = os.open(name, DIR_FLAGS, dir_fd=parent)
            stack.callback(os.close, fd)
            os.fchmod(fd, 0o700)
            return fd

        folders = {"": folder(base, temporary)}
        for name in sorted(files, key=lambda n: n == "EXPORT.json"):  # EXPORT.json last
            parent, _, leaf = name.rpartition("/")
            if parent not in folders:
                folders[parent] = folder(folders[""], parent)
            fd = os.open(leaf, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
                         dir_fd=folders[parent])
            with os.fdopen(fd, "wb") as stream:
                os.fchmod(fd, 0o600)
                stream.write(files[name])
                stream.flush()
                os.fsync(fd)
        os.rename(temporary, run, src_dir_fd=base, dst_dir_fd=base)


def _tar(stream, built):
    with tarfile.open(fileobj=stream, mode="w|", format=tarfile.USTAR_FORMAT) as tar:
        for run, files, *_ in built:
            for name in sorted(files):
                info = tarfile.TarInfo("%s/%s" % (run, name))
                info.size, info.mode, info.mtime, info.uid, info.gid = len(files[name]), 0o600, 0, 0, 0
                tar.addfile(info, io.BytesIO(files[name]))


def main(argv=None):
    parser = argparse.ArgumentParser(prog="records analysis-export", description="Export hash-bound record text for settled runs (read-only).")
    parser.add_argument("--project", required=True)
    pick = parser.add_mutually_exclusive_group(required=True)
    pick.add_argument("--run", help="export this one settled run")
    pick.add_argument("--after", help="export settled runs after this run id ('-' = from the first)")
    parser.add_argument("--max-runs", type=int, default=5)
    sink = parser.add_mutually_exclusive_group(required=True)
    sink.add_argument("--out", help="directory outside the project")
    sink.add_argument("--stdout", action="store_true", help="uncompressed deterministic tar on stdout")
    args = parser.parse_args(argv)
    if not 1 <= args.max_runs <= 100 or not (args.run is None or RUN.fullmatch(args.run)) or not (
            args.after is None or args.after == "-" or RUN.fullmatch(args.after)):
        parser.error("EXPORT_BAD_ARGUMENT")
    base = None
    try:
        if args.out:
            base = Path(os.path.realpath(args.out))
            project = Path(os.path.realpath(args.project))
            if base == project or project in base.parents or base in project.parents:
                raise Refusal("EXPORT_OUT_IN_PROJECT")
            if Path(args.out).is_symlink():
                raise Refusal("EXPORT_UNSAFE_PATH")
        built = _build(args)
        if args.out:
            with contextlib.ExitStack() as stack:
                held = _open_out(args.out, os.path.realpath(args.project))  # held from here to the last write
                stack.callback(os.close, held)
                for run, files, *_ in built:
                    _write(held, run, files)
        else:
            _tar(sys.stdout.buffer, built)
            sys.stdout.buffer.flush()
    except Refusal as refusal:
        print(refusal.code, file=sys.stderr)
        return refusal.status
    except LedgerBusy:
        print("EXPORT_LEDGER_BUSY", file=sys.stderr)
        return 75
    except (OSError, sqlite3.Error):
        print("EXPORT_UNAVAILABLE", file=sys.stderr)
        return 2
    for run, _, state, records, exported in built:
        print("EXPORT_RUN %s analysis_ready=%s records=%d exported=%d" % (run, state, records, exported),
              file=sys.stderr)
    print("EXPORT_OK runs=%d" % len(built), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
