"""Receive DFGL-06A exports into a retained run store and replay them into agency review inputs (DFGL-06, host side).

`records analysis-sync --root R` keeps every received export under `R/.analysis/runs/<run_id>/` (append-only, hash
verified, received in id order) and, on every call, places each run x agency pair that has no final ledger outcome yet
into `R/agencies/<slug>/review/inputs/` (texts, MANIFEST.csv, SOURCES.csv) and rebuilds the review config. It never
writes a fact and never calls a model. See docs/RECORDS-ANALYSIS-LANE.md.
"""
import argparse
import collections
import csv
import datetime
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
from pathlib import Path

from .. import law
from . import analysis_config as ac
from . import analysis_export as ae
from . import finding_review as fr
from . import public_packets as pp

MEMBER = ae.RUN.pattern + r"/(analysis-ready\.json|EXPORT\.json|TEXTS\.csv|texts/[0-9a-f]{64}\.txt)"
MAX = 64 << 20
FINAL = frozenset({"SYNCED", "UNCHANGED", "NO_AGENCIES", "ANALYSIS_READY_MISSING"})
# Not final and not a failure: the agency has records but no analysis profile yet (not enrolled). The pair retries every call
# and `--pending` lists it, but it does not fail the replay (PROFILE_INVALID, TEXT_CONFLICT and CONFIG_INVALID still do).
UNENROLLED = "PROFILE_MISSING"
SOURCES = ("source_id", "request_id", "original_sha256", "pages", "text_sha256", "run_id", "received_at", "received_at_source")


def _load(folder):
    """{relative name: bytes} of a folder; None when anything in it is not a bounded regular file."""
    if folder.is_symlink():
        return None
    files = {}
    for path in sorted(folder.rglob("*")):
        if path.is_dir() and not path.is_symlink():
            continue
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX:
            return None
        files[path.relative_to(folder).as_posix()] = path.read_bytes()
    return files


def _read_tar(stream):
    found = {}
    with tarfile.open(fileobj=stream, mode="r|") as tar:
        for member in tar:
            run = member.name.split("/")[0]
            if not ae.RUN.fullmatch(run):
                raise ValueError("member")
            name = member.name[len(run) + 1:]
            if found.get(run, {}) is None:
                continue
            body = tar.extractfile(member) if member.isreg() and member.size <= MAX else None
            if body is None or not re.fullmatch(MEMBER, member.name) or name in found.get(run, {}):
                found[run] = None
            else:
                found.setdefault(run, {})[name] = body.read()
    return found


def _flag_map(raw, pages):
    """The page_flags cell -> {page number: label}; ValueError unless it is exactly the canonical compact object."""
    def unique(pairs):
        found = {}
        for key, value in pairs:
            if key in found:
                raise ValueError("page_flags")
            found[key] = value
        return found

    def refuse(_):
        raise ValueError("page_flags")

    try:
        value = json.loads(raw, object_pairs_hook=unique, parse_constant=refuse)
    except (TypeError, ValueError, RecursionError):
        raise ValueError("page_flags") from None
    if not isinstance(value, dict) or any(not re.fullmatch(r"[1-9][0-9]{0,8}", k) or v != ae.FLAG for k, v in value.items()):
        raise ValueError("page_flags")
    found = {int(k): v for k, v in value.items()}
    if raw != ae.flag_json(found) or (found and (pages is None or max(found) > pages)):
        raise ValueError("page_flags")
    return found


def _rows(data):
    """TEXTS.csv rows (validated); ValueError on a bad header, agency, hash or page_flags.

    Each row gets `flags`, the {page: label} mapping: empty for the legacy eight-column header (nothing serialised).
    """
    if data is None:
        return []
    reader = csv.DictReader(io.StringIO(data.decode("utf-8"), newline=""))
    rows = list(reader)
    extended = reader.fieldnames == list(ae.FLAG_COLUMNS)
    if not extended and reader.fieldnames != list(ae.COLUMNS) or any(
            not re.fullmatch("[0-9a-f]{64}", r["original_sha256"] or "") or not r["agency_id"] for r in rows):
        raise ValueError("TEXTS.csv")
    for r in rows:
        if not extended:
            r["flags"] = {}
            continue
        if None in r or r["page_flags"] is None:
            raise ValueError("TEXTS.csv")
        pages = int(r["pages"]) if r["state"] == "exported" and re.fullmatch("[0-9]{1,9}", r["pages"] or "") else None
        r["flags"] = _flag_map(r["page_flags"], pages)
        if r["flags"] and r["state"] != "exported":
            raise ValueError("page_flags")
    return rows


def _marked(rows, files):
    """True when every exported row's FLAGGED headers equal its page_flags, and rows of one hash agree (nothing is trusted from a marker alone)."""
    seen = {}
    for r in rows:
        if r["state"] != "exported":
            continue
        try:
            text = files["texts/%s.txt" % r["original_sha256"]].decode("utf-8")
        except (KeyError, UnicodeDecodeError):
            return False
        if ae.ROW_HEADER.fullmatch(text.partition("\n")[0]) and r["pages"] != "":
            return False  # row/line inputs have no pages, including for the public evidence bounds check
        marked = ae.flagged_headers(text)
        if marked != set(r["flags"]) or seen.setdefault(r["original_sha256"], r["flags"]) != r["flags"]:
            return False
    return True


def _verify(run, files):
    try:
        meta = json.loads(files["EXPORT.json"])
        listed, state = meta["files"], meta["analysis_ready"]
        rows = _rows(files.get("TEXTS.csv"))
        names = {"analysis-ready.json", "TEXTS.csv"} if state == "present" else set()
        return (meta["schema"] == ae.SCHEMA and meta["run_id"] == run and state in ("present", "missing")
                and set(listed) == set(files) - {"EXPORT.json"} and names <= set(listed)
                and all(ae._sha(files[n]) == d for n, d in listed.items())
                and all(r["state"] != "exported" or ae._sha(files["texts/%s.txt" % r["original_sha256"]]) == r["text_sha256"]
                        for r in rows)
                and _marked(rows, files))
    except (KeyError, ValueError, TypeError, AttributeError, csv.Error):
        return False


def _runs(root):
    folder = root / ".analysis" / "runs"
    return sorted(p.name for p in folder.iterdir() if ae.RUN.fullmatch(p.name)) if folder.is_dir() else []


def _ledger(root):
    path = root / ".analysis" / "analysis-ledger.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []


def _log(root, **entry):
    path = root / ".analysis" / "analysis-ledger.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    entry["at"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), "a") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")


def receive(root, found):
    """Retain verified exports in id order; stop at the first invalid one. -> True when nothing was refused."""
    store, cursor, clean = root / ".analysis" / "runs", (_runs(root) or ["-"])[-1], True
    for run, files in sorted(found.items()):
        dest = store / run
        if files is None or not _verify(run, files):
            outcome, clean = "EXPORT_INVALID", False
        elif run <= cursor:
            outcome = "RECEIVED_UNCHANGED" if dest.is_dir() and _load(dest) == files else "EXPORT_CONFLICT"
        else:
            tmp = store / ("." + run + ".tmp")
            if tmp.exists():
                shutil.rmtree(tmp)
            for name, data in files.items():
                (tmp / name).parent.mkdir(parents=True, exist_ok=True)
                (tmp / name).write_bytes(data)
            os.rename(tmp, dest)
            outcome = "RECEIVED"
        clean = clean and outcome != "EXPORT_CONFLICT"
        _log(root, kind="receive", run_id=run, outcome=outcome)
        print("RECEIVE %s %s" % (run, outcome))
        if outcome == "EXPORT_INVALID":
            break
    return clean


def _slug(root, agency):
    """-> (slug, None) for the profile whose records_agency_id is agency; (None, UNENROLLED) only when every profile file
    reads as an object with a valid records_agency_id and none names agency; (None, "PROFILE_INVALID") when the matching
    profile has a bad slug or file name, or some profile file is unreadable or lacks a valid records_agency_id (it could be
    this agency's), so a damaged enrolment still fails the replay."""
    unreadable = False
    for path in sorted((root / "profiles").glob("*.json")) if (root / "profiles").is_dir() else []:
        try:
            profile = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            profile = None
        owner = profile.get("records_agency_id") if isinstance(profile, dict) else None
        if not (isinstance(owner, str) and ac.AGENCY_ID.fullmatch(owner)):
            unreadable = True
            continue
        if owner == agency:
            slug = profile.get("slug")
            ok = isinstance(slug, str) and ac.SLUG.fullmatch(slug) and path.name == slug + ".json"
            return (slug, None) if ok else (None, "PROFILE_INVALID")
    return None, ("PROFILE_INVALID" if unreadable else UNENROLLED)


def _merge_csv(path, header, rows, key):
    """Append rows whose key is not in the file yet; -> number appended."""
    have, fresh = set(), []
    if path.exists():
        with open(path, newline="") as handle:
            have = {tuple(r[c] for c in key) for r in csv.DictReader(handle)}
    for row in rows:
        if tuple(row[c] for c in key) not in have:
            have.add(tuple(row[c] for c in key))
            fresh.append(row)
    if fresh or not path.exists():
        with open(path, "a", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=header, lineterminator="\n")
            if handle.tell() == 0:
                writer.writeheader()
            writer.writerows(fresh)
    return len(fresh)


def _place(root, run, agency, files, rows, dry):
    """-> (outcome, slug, new_texts, config) for one run x agency pair; writes nothing when dry."""
    if not agency:
        missing = json.loads(files["EXPORT.json"])["analysis_ready"] == "missing"
        return ("ANALYSIS_READY_MISSING" if missing else "NO_AGENCIES"), "", 0, ""
    slug, problem = _slug(root, agency)
    if problem:
        return problem, "", 0, ""
    mine = [r for r in rows if r["agency_id"] == agency and r["state"] == "exported"]
    inputs = root / "agencies" / slug / "review" / "inputs"
    texts = {r["original_sha256"]: files["texts/%s.txt" % r["original_sha256"]] for r in mine}
    fresh = [sha for sha in sorted(texts) if not (inputs / "records" / (sha + ".txt")).exists()]
    # An existing review input is an analysis snapshot: a later export that differs from it only in the FLAGGED token of
    # whole PAGE header lines (a page confirmed or newly flagged since) syncs its SOURCES row and leaves the input untouched.
    if any((old := (inputs / "records" / (sha + ".txt")).read_bytes()) != texts[sha] and not ae.annotation_only(old, texts[sha])
           for sha in set(texts) - set(fresh)):
        return "TEXT_CONFLICT", slug, 0, ""
    if dry:
        return "WOULD_SYNC", slug, len(fresh), ""
    (inputs / "records").mkdir(parents=True, exist_ok=True)
    for sha in fresh:
        (inputs / "records" / (".%s.tmp" % sha)).write_bytes(texts[sha])
        os.replace(inputs / "records" / (".%s.tmp" % sha), inputs / "records" / (sha + ".txt"))
    changed = _merge_csv(inputs / "records" / "MANIFEST.csv", ("file", "orig_sha256"),
                         [{"file": sha + ".txt", "orig_sha256": sha} for sha in sorted(texts)], ("orig_sha256",))
    changed += _merge_csv(inputs / "SOURCES.csv", SOURCES, [
        {"source_id": "REC-" + r["original_sha256"][:12], "request_id": r["request_id"], "original_sha256": r["original_sha256"],
         "pages": r["pages"], "text_sha256": r["text_sha256"], "run_id": run, "received_at": r["received_at"],
         "received_at_source": r["received_at_source"]} for r in mine], ("original_sha256", "run_id"))
    config = ac.write_config(root, slug)
    if config not in ("CONFIG_WRITTEN", "CONFIG_UNCHANGED"):
        return "CONFIG_INVALID", slug, len(fresh), config
    return ("SYNCED" if changed or config == "CONFIG_WRITTEN" else "UNCHANGED"), slug, len(fresh), config


def _pairs(root):
    """[(run, agency, last ledger outcome or None)] for every retained run x agency pair, in order."""
    last = {(e["run_id"], e["agency_id"]): e["outcome"] for e in _ledger(root) if e.get("kind") == "sync"}
    store, pairs = root / ".analysis" / "runs", []
    for run in _runs(root):
        texts = store / run / "TEXTS.csv"
        for agency in sorted({r["agency_id"] for r in _rows(texts.read_bytes() if texts.exists() else None)}) or [""]:
            pairs.append((run, agency, last.get((run, agency))))
    return pairs


def sync(root, dry):
    """Process every pending pair in run-id order. -> number of pairs still pending, not counting UNENROLLED ones."""
    loaded, still, unenrolled = {}, 0, 0
    for run, agency, last in _pairs(root):
        if last in FINAL:
            continue
        files = loaded.setdefault(run, _load(root / ".analysis" / "runs" / run))
        outcome, slug, fresh, config = _place(root, run, agency, files, _rows(files.get("TEXTS.csv")), dry)
        if not dry and (outcome in FINAL or outcome != last):
            _log(root, kind="sync", run_id=run, agency_id=agency, slug=slug, outcome=outcome, new_texts=fresh, config=config)
        unenrolled += outcome == UNENROLLED
        still += outcome not in FINAL and outcome != UNENROLLED
        print("SYNC %s %s %s new_texts=%d" % (run, agency or "-", outcome, fresh))
    print("SYNC_DONE pending=%d" % still + (" profile_missing=%d" % unenrolled if unenrolled else ""))
    return still


def sync_main(argv=None):
    parser = argparse.ArgumentParser(prog="records analysis-sync", description=__doc__)
    parser.add_argument("--root", required=True)
    parser.add_argument("--receive", action="store_true", help="receive exports from DIR or --tar FILE|- (receipt only)")
    parser.add_argument("dir", nargs="?")
    parser.add_argument("--tar")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--last-received", action="store_true")
    parser.add_argument("--pending", action="store_true")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    modes, source = [args.receive, args.last_received, args.pending], (args.dir is not None) + (args.tar is not None)
    if sum(modes) > 1 or source != int(args.receive) or (args.dry_run and any(modes)):
        parser.error("choose one of --receive (DIR | --tar FILE|-), --last-received, --pending, or none (replay)")
    root = Path(args.root).resolve()
    if (root.exists() and not root.is_dir()) or ac._flock_review().under(root, ac.REPO) or ac._store_like(root):
        print("ROOT_REFUSED")
        return 1
    if args.last_received:
        print((_runs(root) or ["-"])[-1])
    elif args.pending:
        for run, agency, last in _pairs(root):
            if last not in FINAL:
                print(run, agency or "-", last or "NOT_SYNCED")
    elif args.receive:
        os.umask(0o077)
        try:
            if args.dir:
                found = {p.name: _load(p) for p in sorted(Path(args.dir).iterdir()) if ae.RUN.fullmatch(p.name)}
            elif args.tar == "-":
                found = _read_tar(sys.stdin.buffer)
            else:
                with open(args.tar, "rb") as handle:
                    found = _read_tar(handle)
        except (tarfile.TarError, ValueError, OSError):
            print("EXPORT_INVALID")
            return 1
        (root / ".analysis" / "runs").mkdir(parents=True, exist_ok=True)
        return 0 if receive(root, found) else 1
    else:
        os.umask(0o077)
        return 1 if sync(root, args.dry_run) else 0
    return 0


def _review(tool, verb, config):
    """-> (exit code, stdout) of one flock_review verb run as a subprocess (the tests count the `run` calls here)."""
    done = subprocess.run([sys.executable, "-B", str(tool), verb, str(config)] + (["--json"] if verb == "status" else []),
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False)
    return done.returncode, done.stdout


def _status(tool, config):
    """-> (flock-review-status-v1 document or None when refused, sha256 of its bytes)."""
    text = _review(tool, "status", config)[1]
    try:
        doc = json.loads(text)
    except ValueError:
        return None, ""
    return (doc if isinstance(doc, dict) and not doc.get("errors") and doc.get("stages") else None), ae._sha(text.encode())


def _key(config, status_sha, config_sha):
    """The UNCHANGED key: status document, config and review state (FACTS.csv then FACT-REVIEWS.csv bytes, `missing` when absent)."""
    facts = Path(config["compare"]["facts"])
    review = b"".join(p.read_bytes() if p.is_file() else b"missing" for p in (facts, facts.with_name("FACT-REVIEWS.csv")))
    return {"status_sha256": status_sha, "config_sha256": config_sha, "review_sha256": ae._sha(review)}


def _tick_one(tool, path, last, dry):
    """-> (outcome, status document or None, key); runs the DAG to its next wait only when the key moved."""
    if not tool.is_file():
        return "ERROR REVIEW_TOOL_MISSING", None, {}
    try:
        if not ac.SLUG.fullmatch(path.parent.name) or path.resolve() != path or not path.is_file():
            return "ERROR CONFIG", None, {}
        text = path.read_bytes()
        config, config_sha = json.loads(text), ae._sha(text)
        review = config["review"]
        out = path.parent / "review"
        if review["slug"] != path.parent.name or Path(review["out"]) != out or out.resolve() != out:
            return "ERROR CONFIG", None, {}
        doc, sha = _status(tool, path)
        key = _key(config, sha, config_sha)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return "ERROR CONFIG", None, {}
    if doc is None:
        return "ERROR CONFIG", None, {}
    if doc["locked"] == "yes":
        return "ERROR LOCKED", doc, key
    if last and last["outcome"][:5] != "ERROR" and all(last.get(k) == v for k, v in key.items()):
        return "UNCHANGED", doc, key
    if dry:
        return "WOULD_RUN", doc, key
    before = doc["next"]
    code = _review(tool, "run", path)[0]
    doc, sha = _status(tool, path)
    if doc is None:
        return "ERROR CONFIG", None, {}
    stage, key = doc["next"], _key(config, sha, config_sha)
    row = next((r for r in doc["stages"] if r["id"] == stage), {})
    failed = next((r["id"] for r in doc["stages"] if r["state"] == "failed"), stage)
    if code == 1:
        return ("ERROR LOCKED" if doc["locked"] == "yes" else "ERROR FAILED %s" % failed), doc, key
    return ("DONE" if stage is None else "WAITING " + stage if row.get("kind") == "wait" else "ADVANCED %s→%s" % (before, stage)), doc, key


def _wait_paths(root, tool, slug, c, stage, profile):
    """Match the mark's full input list against this agency's generated layout, including on UNCHANGED ticks."""
    base = root / "agencies" / slug
    out = base / "review"
    if c["path"] != base / "review-config.json" or c["slug"] != slug or c["out"] != out:
        raise ValueError("agency")
    if stage == "fact-drafts":
        drafts = out / "facts" / "drafts"
        sources = out / "inputs" / "SOURCES.csv"
        if c["FO"] != out / "facts" or drafts.resolve() != drafts or sources.resolve() != sources:
            raise ValueError("draft layout")
        if drafts.exists() and not drafts.is_dir():
            raise ValueError("draft directory")
        files = tool.wait_files(c, stage)
        if any(p.parent != drafts or not re.fullmatch(r"\w[\w. -]*\.yaml", p.name) or
               p.is_symlink() or not p.is_file() for p in files):
            raise ValueError("draft name")
        return files or [drafts / "*.yaml"]

    files = tool.wait_files(c, stage)
    if not files or any(not isinstance(p, Path) or p.resolve() != p or not str(p).isprintable() for p in files):
        raise ValueError("wait path")
    if stage == "rules-read":
        ac._validate(profile, slug)
        if files != tool.wait_files({"cfg": profile}, stage):
            raise ValueError("profile inputs")
        # A profile may refer to shared material. Keep the wait visible but never offer a partial
        # list or hand a shared reference to workers as a writable file.
        inputs = root / "inputs"
        for p in files:
            if inputs not in p.parents or not all(re.fullmatch(r"\w[\w. -]*", part) for part in p.relative_to(inputs).parts):
                return []
        return files

    compare = out / "compare"
    expected = {"assess": [compare / "ASSESSMENTS.yaml"], "f3-findings": [compare / "F3-FINDINGS.yaml"],
                "verify": [compare / "VERIFY.csv", compare / "VERIFY.md"],
                "f4": [compare / "store" / "agencies" / slug / "runs" / c["date"] / "VERIFY.csv"]}
    if files != expected.get(stage):
        raise ValueError("stage inputs")
    return files


def _entry(root, tool, slug, path, doc, key):
    """One needs-model.json entry for an agency whose next stage is a wait (ids, families and paths only)."""
    c, stage = tool.context(path), doc["next"]
    if ae._sha(path.read_bytes()) != key["config_sha256"]:
        raise ValueError("configuration changed during review")

    def rel(p):
        return p.relative_to(root).as_posix()

    marks = {r["id"]: (r["mark"] or {}).get("provider") for r in doc["stages"]}
    source = root / "profiles" / (slug + ".json")
    try:
        profile = ac._read_regular(source) if source.resolve() == source else None
        agency = profile.get("records_agency_id")
    except (OSError, ValueError, AttributeError):
        profile, agency = None, None
    files = [rel(p) for p in _wait_paths(root, tool, slug, c, stage, profile)]
    row = next(r for r in doc["stages"] if r["id"] == stage)
    return {"agency": slug, "records_agency_id": agency, "stage": stage, "role": "verify" if stage in ("verify", "f4") else "author",
            "author_family": marks.get("f3-findings") or marks.get("assess"), "verify_family": marks.get("verify") if stage == "f4" else None,
            "input_fp": ae._sha((json.dumps(row, sort_keys=True) + key["config_sha256"]).encode()), "wait_files": files, "config": rel(path),
            "sources": rel(c["out"] / "inputs" / "SOURCES.csv") if stage == "fact-drafts" else None}


PACKET_SCHEMA, DAYTIME = "records-analysis-packet-v2", re.compile(r"\d{4}-\d{2}-\d{2}T\S*Z")
STAGED = ("PACKET_STAGED", "PACKET_WITHDRAW_STAGED")  # the outcomes that write an outbox file


def _tool(name):
    spec = importlib.util.spec_from_file_location("_analysis_" + name, ac.REPO / "tools" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _table(path):
    try:
        with open(path, newline="", encoding="utf-8") as handle:
            return list(csv.DictReader(handle))
    except (OSError, ValueError, csv.Error):
        return []


def _file_sha(path):
    return ae._sha(path.read_bytes()) if path.is_file() else "missing"


def _law_package(root, agency):
    """-> (retained law_package ref, loaded package or None, code or None) from the newest analysis-ready.json listing the agency."""
    for run in reversed(_runs(root)):
        try:
            ready = json.loads((root / ".analysis" / "runs" / run / "analysis-ready.json").read_text(encoding="utf-8"))
            ref = next(a["law_package"] for a in ready["agencies"] if a["agency_id"] == agency)
            package = law.load_package(ref["id"])
        except (StopIteration, FileNotFoundError):  # a run with no analysis-ready.json (EXPORT analysis_ready=missing) is skipped
            continue
        except (OSError, ValueError, KeyError, TypeError):
            return None, None, "EVIDENCE_LAW_UNAVAILABLE"
        return ref, package, None if package["status"] == ref["status"] else "EVIDENCE_LAW_MISMATCH"
    return None, None, "EVIDENCE_LAW_UNAVAILABLE"


def _first(rows):
    """The earliest-received SOURCES row; every provenance field of a document comes from this one row."""
    return min(rows, key=lambda r: r["received_at"])


def _hold(row, code, ids, reason=None):
    held = {"finding_id": row["finding_id"], "code": code, "ids": sorted(ids)}
    return dict(held, reason=reason) if reason is not None else held  # a private reason only for a rejected finding


def _whole(value):
    """A positive whole number from a genuine int or a canonical ASCII decimal string; None otherwise (never coerced or repaired)."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value if value >= 1 else None
    return int(value) if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,8}", value, re.ASCII) else None


def _row_places(inputs, sources, shas):
    """-> {sha256: locator words} for the cited row/line records, which have no page count. Only the exact input bytes the
    earliest-received SOURCES row names are read; anything else is left out, so its count stays unknown."""
    places = {}
    for sha in shas:
        first = _first(sources[sha])
        if first.get("pages") != "":
            continue
        try:
            data = (inputs / "records" / (sha + ".txt")).read_bytes()
        except OSError:
            continue
        found = ae.row_places(data) if ae._sha(data) == first.get("text_sha256") else []
        if found:
            places[sha] = found
    return places


def _page_hold(ids, facts, sources, places=None):
    """-> EVIDENCE_PAGE_OUT_OF_RANGE / EVIDENCE_PAGE_COUNT_UNKNOWN when a cited fact page is not a page of its record, else None.

    The count comes from the one earliest-received SOURCES row the packet's provenance uses, or, for a row/line record, from the
    number of locators in that row's text (`places`). Page syntax first, then unknown counts, then bounds.
    """
    pairs = [(_whole(facts[i]["page"]), _whole(_first(sources[facts[i]["source_sha256"]]).get("pages"))
              or len((places or {}).get(facts[i]["source_sha256"], ())) or None) for i in ids]
    if any(page is None for page, _ in pairs):
        return "EVIDENCE_PAGE_OUT_OF_RANGE"
    if any(count is None for _, count in pairs):
        return "EVIDENCE_PAGE_COUNT_UNKNOWN"
    return "EVIDENCE_PAGE_OUT_OF_RANGE" if any(page > count for page, count in pairs if page and count) else None


def _flag_hold(ids, facts, flags):
    """-> EVIDENCE_PAGE_UNCONFIRMED when a cited page is flagged (read with a flag, not yet confirmed) or its flag evidence is unreadable."""
    for i in ids:
        marked = (flags or {}).get(facts[i]["source_sha256"], frozenset())
        if marked is None or _whole(facts[i]["page"]) in marked:
            return "EVIDENCE_PAGE_UNCONFIRMED"
    return None


def _redaction_open(facts, store, slug):
    """-> the cited records (sha256, sorted) that have a redaction record which is not finished (unsigned, unreadable, mismatched).

    The same eligibility rule as tools/flock_publish.py; a record with no redaction record is not listed (AGE-893).
    """
    redaction, found = _tool("flock_redaction_record"), []
    for sha in sorted({r.get("source_sha256") or "" for r in facts.values()}):
        if not pp.SHA.fullmatch(sha):
            continue
        places = [r.get("source_path") or "" for r in facts.values() if r.get("source_sha256") == sha]
        if redaction.eligibility(store, slug, sha, redaction.original_hash(store, places))[0] == "ineligible":
            found.append(sha)
    return found


def _supersede(folder, slug, name):
    """Set aside this agency's not-yet-imported outbox files: only the newest state is imported."""
    for old in sorted(folder.glob("*.json")):
        if old.name != name and re.fullmatch(re.escape(slug) + r"-[0-9a-f]{12}\.json", old.name):
            (folder / "superseded").mkdir(mode=0o700, exist_ok=True)
            os.replace(old, folder / "superseded" / old.name)


def _current_flags(root, slug, agency, shas):
    """-> {sha256: frozenset of flagged pages, or None when its latest evidence is malformed} from the newest synced retained run.

    Only a run whose last sync outcome for this agency is SYNCED or UNCHANGED counts; runs are ordered by run id (never by mail date),
    so a later export that confirmed a page clears it, while failed, pending or conflicting runs clear nothing. The evidence text must
    equal the analysis input once only the FLAGGED token of whole PAGE header lines is ignored; anything else holds conservatively.
    """
    synced = {e["run_id"]: e["outcome"] for e in _ledger(root) if e.get("kind") == "sync" and e.get("agency_id") == agency}
    inputs, current = root / "agencies" / slug / "review" / "inputs" / "records", {}
    for run in _runs(root):
        if synced.get(run) not in ("SYNCED", "UNCHANGED"):
            continue
        try:
            files = _load(root / ".analysis" / "runs" / run)
            rows = [r for r in _rows(files.get("TEXTS.csv")) if r["agency_id"] == agency and r["state"] == "exported"]
        except (OSError, ValueError, AttributeError, TypeError, csv.Error):
            current.update(dict.fromkeys(shas))  # an unreadable newest run: hold what we cannot show
            continue
        for r in rows:
            sha = r["original_sha256"]
            if sha not in shas:
                continue
            try:
                evidence = files["texts/%s.txt" % sha].decode("utf-8")
                same = ae.unflagged(evidence) == ae.unflagged((inputs / (sha + ".txt")).read_text(encoding="utf-8"))
                consistent = ae.flagged_headers(evidence) == set(r["flags"])
            except (KeyError, OSError, UnicodeDecodeError):
                same = consistent = False
            current[sha] = frozenset(r["flags"]) if same and consistent else None
    return current


def _packet_one(row, found, facts, sources, ref, package, agency, slug, draft, gate=None, ambiguous=False, flags=None,
                places=None, redacting=()):
    """-> (packet entry, None) or (None, (code, ids[, private reason])); every join is frozen in the spec and nothing is invented.

    `gate(finding_id, found, ambiguous)` is the human finding review (DF2007-05); without one every finding is held FINDING_UNREVIEWED.
    `flags` ({sha256: flagged pages or None}, DF2007-07) holds a finding that cites a page read only with a flag; without it none is held.
    """
    ids = [i for i in found["fact_ids"].split(";") if i]
    for code, bad in (("EVIDENCE_FACT_MISSING", lambda f: f is None), ("EVIDENCE_FACT_UNREVIEWED", lambda f: f["status"] == "unreviewed"),
                      ("EVIDENCE_FACT_DISPUTED", lambda f: f["status"] == "disputed"),
                      ("EVIDENCE_SOURCE_UNKNOWN", lambda f: f["status"] != "checked" or f["kind"] != "record" or f["source_sha256"] not in sources)):
        if not ids or any(bad(facts.get(i)) for i in ids):
            return None, (code, ids)
    docs, cites = {}, []
    for i in ids:
        sha = facts[i]["source_sha256"]
        first = _first(sources[sha])
        if not DAYTIME.fullmatch(first["received_at"]):
            return None, ("EVIDENCE_DATE_UNAVAILABLE", ids)
        docs[sha] = {"sha256": sha, "date_received": first["received_at"][:10], "source_request": first["request_id"], "redaction_ids": [],
                     "use_restriction": False}
        rows, at = (places or {}).get(sha, []), _whole(facts[i]["page"])
        where = rows[at - 1] if at and at <= len(rows) else "page %s" % facts[i]["page"]  # out of range is held below
        cites.append({"ref": "record %s %s (%s)" % (sha[:12], where, i), "verified": True})
    rules = {r["rule_id"]: r for r in package["rules"]}
    rule_ids = [i for i in found["rule_ids"].split(";") if i]
    cited = [i for i in rule_ids if package["status"] == "reviewed" and rules.get(i, {}).get("review") == "verified"]
    cites += [{"ref": rules[i]["citation"], "verified": True} for i in cited]
    requests = {d["source_request"] for d in docs.values()}
    packet = {"kind": "finding", "agency_key": agency, "request_id": requests.pop() if len(requests) == 1 else "",
              "source": "fr-" + ae._sha((slug + "\x1f" + row["finding_id"]).encode())[:24], "title": found["topic"],
              "text": found["claim"] + ("\n\n" + draft + ". The %s law package is draft and unreviewed." % ref["id"] if package["status"] == "draft" else ""),
              "documents": sorted(docs.values(), key=lambda d: d["sha256"]), "citations": cites}
    if "\n" in packet["title"] or len(packet["title"]) > pp.MAX_TITLE:
        return None, ("EVIDENCE_TITLE_INVALID", ids)
    if not isinstance(agency, str) or pp.KEY.fullmatch(agency) is None:
        return None, ("EVIDENCE_AGENCY_INVALID", ids)
    try:
        pp.clean(dict(packet, finding_state=pp.PUBLIC_STATE))  # the lint sees the state the packet gets only after the human review below
    except pp.PacketError as exc:
        return None, ("EVIDENCE_REFUSED " + exc.code, ids)
    code = (_page_hold(ids, facts, sources, places) or _flag_hold(ids, facts, flags)  # after every existing check (DF2007-04); then the finding review
            or ("EVIDENCE_REDACTION_OPEN" if any(facts[i]["source_sha256"] in redacting for i in ids) else None))
    if code:
        return None, (code, ids)
    held = gate(row["finding_id"], found, ambiguous) if gate else ("FINDING_UNREVIEWED", None)  # last: a human decision on the exact finding
    if held:
        return None, (held[0], ids) + ((held[1],) if held[1] is not None else ())
    packet["finding_state"] = pp.PUBLIC_STATE
    return {"packet": packet, "provenance": {
        "finding_id": row["finding_id"], "fact_ids": ids, "rule_ids": cited, "withheld_rule_ids": [i for i in rule_ids if i not in cited],
        "withheld_policy_refs": [i for i in found["policy_refs"].split(";") if i],
        "documents": [{"sha256": d["sha256"], "run_id": f["run_id"], "received_at": f["received_at"], "received_at_source": f["received_at_source"]}
                      for d in packet["documents"] for f in [_first(sources[d["sha256"]])]]}}, None


def _evaluate(root, slug, config, gate=None):
    """Read-only: every PUBLIC-OK finding of one agency's configured run joined to its checked evidence and (through gate) its human review.

    `gate(finding_id, found, ambiguous) -> None | (hold code, private reason or None)` is the last hold. Shared by the packet step and
    `finding_review.list_findings`, so neither approximates the other's eligibility from a stale outbox.
    """
    facts_tool = _tool("flock_facts")
    out, store = Path(config["review"]["out"]), Path(config["facts_intake"]["fact_store"])
    run = Path(config["compare"]["f3"]["store"]) / "agencies" / slug / "runs" / config["review"]["run_date"]
    folder = store / "agencies" / slug
    try:
        agency = json.loads((root / "profiles" / (slug + ".json")).read_text(encoding="utf-8")).get("records_agency_id")
    except (OSError, ValueError, AttributeError):
        agency = None
    ok, listed = _table(run / "PUBLIC-OK.csv"), _table(run / "FINDINGS.csv")
    findings = {r["finding_id"]: r for r in listed}
    dups = {i for table in (ok, listed) for i, n in collections.Counter(r["finding_id"] for r in table).items() if n > 1}  # never approvable
    draft = _tool("flock_compare").DRAFT
    rows, _, codes = facts_tool.read_reviewed(store, slug)
    facts, sources = {r["fact_id"]: r for r in rows}, {}
    for r in _table(out / "inputs" / "SOURCES.csv"):
        sources.setdefault(r["original_sha256"], []).append(r)
    ref, package, law_code = _law_package(root, agency)
    flags = _current_flags(root, slug, agency, set(sources)) if agency and sources else {}
    cited = {facts[i]["source_sha256"] for row in ok for i in (findings.get(row["finding_id"]) or {}).get("fact_ids", "").split(";")
             if i in facts}
    places = _row_places(out / "inputs", sources, cited & set(sources))
    redacting = _redaction_open(facts, store, slug)
    results = []
    for row in ok:
        found, entry, hold = findings.get(row["finding_id"]), None, None
        if found is None:
            hold = _hold(row, "EVIDENCE_FINDING_MISSING", [])
        elif codes or law_code:
            hold = _hold(row, "EVIDENCE_" + codes[0] if codes else law_code, found["fact_ids"].split(";"))
        else:
            entry, bad = _packet_one(row, found, facts, sources, ref, package, agency, slug, draft, gate, row["finding_id"] in dups, flags,
                                     places, redacting)
            hold = _hold(row, *bad) if bad else None
        results.append((row, found, entry, hold))
    paths = [run / "PUBLIC-OK.csv", run / "FINDINGS.csv", folder / "FACTS.csv", folder / "FACT-REVIEWS.csv", out / "inputs" / "SOURCES.csv"]
    inputs = dict(zip(("public_ok", "findings", "facts", "fact_reviews", "sources"), map(_file_sha, paths)))
    inputs["law_package"] = _file_sha(law.package_path(ref["id"])) if ref else "missing"
    return {"agency": agency, "run": run, "ok": ok, "results": results, "dups": dups, "facts": facts, "inputs": inputs, "places": places,
            "packets": [e for _, _, e, _ in results if e], "held": [h for _, _, _, h in results if h], "redacting": redacting}


def _packets(root, slug, config):
    """-> (outcome line, ledger fields) for one DONE agency: the PUBLIC-OK findings as finding packets in the outbox (DFGL-07g)."""
    review, reviews = ac._flock_review(), fr.Reviews(root)
    ev = _evaluate(root, slug, config, lambda fid, found, dup: reviews.gate(slug, found, dup))
    ok, packets, held = ev["ok"], ev["packets"], ev["held"]
    body = {"schema": PACKET_SCHEMA, "agency_id": ev["agency"], "slug": slug, "inputs": ev["inputs"], "packets": packets, "held": held}
    if ev["redacting"]:  # the import cancels open packets that cite these records; the container cannot read the fact store
        body["redaction_open"] = ev["redacting"]
    key = ae._sha(json.dumps(body, sort_keys=True).encode())
    counts = {}
    for h in held:
        counts[h["code"]] = counts.get(h["code"], 0) + 1
    summary = "n=%d held=%d%s" % (len(packets), len(held), "".join(" %s=%d" % kv for kv in sorted(counts.items())))
    name = "%s-%s.json" % (slug, key[:12])
    last = next((e.get("key") for e in reversed(_ledger(root)) if e.get("kind") == "packet" and e.get("agency") == slug and e.get("outcome") in STAGED), None)
    if packets or ev["redacting"]:
        outcome = "PACKET_UNCHANGED" if key == last else STAGED[0] if packets else STAGED[1]
    else:
        outcome = "PACKET_NOTHING_OK" if not ok else "PACKET_ALL_HELD"
    if outcome in STAGED:
        return outcome, key, name, summary, (review, root / ".analysis" / "packet-outbox" / name, (json.dumps(dict(body, key=key), indent=1, sort_keys=True) + "\n").encode())
    return outcome, key, name, summary, None


def _apply_findings(root, journal, dry):
    """Apply the console's journaled finding decisions before any DAG step or packet staging. False: the pass is refused."""
    from . import console_journal as cj, finding_review_apply as fa
    try:
        fd = os.open(journal, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > cj.MAX_JOURNAL:
                raise OSError("journal_unusable")
            raw = os.pread(fd, st.st_size, 0)
        finally:
            os.close(fd)
        results = fa.apply_journal(root, raw, dry_run=dry)
    except fa.ApplyError as exc:
        print("FINDING_APPLY_REFUSED %s" % exc.code)
        return False
    except (OSError, fr.FindingReviewError):
        print("FINDING_APPLY_REFUSED finding_apply_io")
        return False
    for ident, action, result in results:
        print("finding-decision %s %s %s" % (ident[:12], action, result))
    return True


def tick_main(argv=None):
    parser = argparse.ArgumentParser(prog="records analysis-tick", description="Advance every agency review DAG to its next model wait (DFGL-07f).")
    parser.add_argument("--root", required=True)
    parser.add_argument("--max-agencies", type=int, default=20)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--from-journal", metavar="FILE", help="first apply the console's journaled finding_review decisions (DF2007-06)")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    root = Path(args.root).resolve()
    if not (root / ".analysis" / "LANE-ON").exists():
        print("ANALYSIS_LANE_OFF")
        return 0
    if not root.is_dir() or root == ac.REPO or ac.REPO in root.parents or ac._store_like(root):
        print("ROOT_REFUSED")
        return 1
    os.umask(0o077)
    if args.from_journal and not _apply_findings(root, args.from_journal, args.dry_run):
        return 1
    tool, last, entries = ac.REPO / "tools" / "flock_review.py", {}, []
    review = ac._flock_review() if tool.is_file() else None
    for e in _ledger(root):
        if e.get("kind") == "tick":
            last[e["agency"]] = e
    counts, hard = dict.fromkeys("AWDE", 0), False
    for path in sorted(root.glob("agencies/*/review-config.json"))[:max(args.max_agencies, 0)]:
        slug = path.parent.name
        outcome, doc, key = _tick_one(tool, path, last.get(slug), args.dry_run)
        row = next((r for r in doc["stages"] if r["id"] == doc["next"]), {}) if doc else {}
        waiting, notice = row.get("kind") == "wait", ""
        if doc and waiting:
            try:
                entry = _entry(root, review, slug, path, doc, key)
                if not entry["wait_files"]:
                    notice = " LOCAL_REVIEW_ONLY"
                entries.append(entry)
            except (OSError, ValueError, KeyError, TypeError, RuntimeError, review.Fail):
                if not outcome.startswith("ERROR"):
                    outcome = "ERROR WAIT_PATH"
        counts["E" if outcome[:5] == "ERROR" else "A" if outcome[:8] == "ADVANCED" else "W" if waiting else "D" if doc and not doc["next"] else "A"] += 1
        hard = hard or (outcome[:5] == "ERROR" and outcome != "ERROR LOCKED")
        if not args.dry_run:
            _log(root, kind="tick", agency=slug, outcome=outcome, **key)
        state = "" if outcome != "UNCHANGED" else " DONE" if not doc["next"] else " %s%s" % ("WAITING " if waiting else "AT ", doc["next"])
        print("%s %s%s%s" % (slug, outcome, state, notice))
        if doc and not doc["next"] and outcome[:5] != "ERROR":
            packet, pkey, name, summary, write = _packets(root, slug, json.loads(path.read_text()))
            if write and not args.dry_run:
                write[0].put(write[1], write[2])
                _supersede(write[1].parent, slug, name)
            if not args.dry_run:
                _log(root, kind="packet", agency=slug, outcome=packet, key=pkey, summary=summary)
            print("%s %s%s %s" % (slug, packet, " " + name if packet in STAGED else "", summary))
    if review and not args.dry_run:
        body = {"schema": "records-needs-model-v1", "generated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "entries": sorted(entries, key=lambda e: e["agency"])}
        review.put(root / ".analysis" / "needs-model.json", (json.dumps(body, indent=1, sort_keys=True) + "\n").encode())
    print("analysis: %(A)d advanced, %(W)d waiting for a model, %(D)d done, %(E)d errors" % counts)
    return 1 if hard else 0


if __name__ == "__main__":
    sys.exit(sync_main())
