"""Model-checked OCR pages (AGE-2698; G 12-10 card A: "let a model check the pages; it confirms only clear matches and sends
me any doubtful page").

``prepare`` renders each waiting page of one pinned scope (``ocr_review.MODEL_CHECK_SCOPES``) from its original PDF with
``pdftoppm`` at 150 dpi and writes, into a new private directory, the page image, the exact OCR text the console export
holds for it and ``checks.json``: page id, derivative hash, confidence, image and text hashes, and an empty verdict; a pinned
page that is already decided or not in the export's capped list is listed as skipped. A vision model then
compares each image with its text and fills ``verdict`` (``MATCH`` or ``DOUBT``) and a one-line ``reason``, and the
top-level ``model`` name; this module calls no model.

``record`` (a dry run unless ``--apply``) journals ``ocr_confirm`` for every MATCH page as actor ``model:<model>/<scope>``,
exactly like the console's Confirm button, and lists each DOUBT page for G. It checks every page before writing any
journal line: malformed checks are refused whole, and it refuses a page outside the scope, one that is no longer waiting
in the pinned export, one whose derivative, confidence or text changed since ``prepare``, and one whose image or text
file (what the model was shown) changed. The next ``records decisions-apply`` marks the page with
``ocr_review.MODEL_LABEL``, never a person's label. Nothing is rejected by a model, sent or published.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from . import console_journal as cj, console_ocr, console_snapshot as snap, ocr_review

SCHEMA = "ocr-model-check-v1"
VERDICTS = ("MATCH", "DOUBT")
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,47}")
SHA = re.compile(r"[0-9a-f]{64}")
ROUTE = "ocr-model-check"
DPI = "150"
DESCRIPTION = "Model-checked OCR pages (AGE-2698): prepare page images and text, then journal the model's clear matches."


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _rows(export_root, decisions_dir=None):
    """(pin, {page id: row}) from the pinned export, with any journaled-but-unapplied decision as ``pending_apply``."""
    pin = snap.Pinner(str(export_root)).pin()
    notes = cj.overlay(str(decisions_dir), pin) if decisions_dir is not None else {}
    return pin, {r["id"]: r for r in cj.JournalSource(pin, notes).ocr_pages()["rows"]}


def _open(row):
    return row["state"] == "pending" and not str(row.get("pending_apply") or "").startswith("pending apply")


def prepare(export_root, scope, pdfs, out):
    pages = ocr_review.MODEL_CHECK_SCOPES[scope]
    originals = {}
    for path in pdfs:
        originals[_sha(Path(path).read_bytes())] = Path(path)
    missing = {sha for sha, _ in pages} - set(originals)
    if missing:
        raise ValueError("original_missing: " + ",".join(sorted(s[:12] for s in missing)))
    pin, rows = _rows(export_root)
    out.mkdir(mode=0o700)
    checks, skipped = [], []
    for sha, page in sorted(pages):
        ident = console_ocr.page_id(sha, page)
        row = rows.get(ident)
        if row is None or not _open(row) or not console_ocr.complete_text(row):
            skipped.append(ident)  # decided already, or not (yet) in the export's capped list: nothing to check now
            continue
        stem = "%s-p%d" % (sha[:12], page)
        subprocess.run(["pdftoppm", "-r", DPI, "-png", "-singlefile", "-f", str(page), "-l", str(page),
                        str(originals[sha]), str(out / stem)], check=True, stdin=subprocess.DEVNULL)
        text = row["text"].encode("utf-8")
        (out / (stem + ".txt")).write_bytes(text)
        checks.append({"id": ident, "derivative_sha256": row["derivative_sha256"], "confidence": row["confidence"],
                       "image": stem + ".png", "image_sha256": _sha((out / (stem + ".png")).read_bytes()),
                       "text_sha256": _sha(text), "verdict": None, "reason": None})
    if not checks:
        raise ValueError("no_page_waiting_with_full_text")
    doc = {"schema": SCHEMA, "scope": scope, "export_name": pin.name, "model": None, "pages": checks, "skipped": skipped}
    (out / "checks.json").write_text(json.dumps(doc, indent=1, sort_keys=True) + "\n")
    return doc


def _refusal(check, row, scope, folder):
    sha, _, page = check["id"].rpartition("-")
    if (sha, int(page)) not in ocr_review.MODEL_CHECK_SCOPES[scope]:
        return "out_of_scope"
    if row is None or not _open(row):
        return "not_waiting"
    if (row["derivative_sha256"], row["confidence"]) != (check["derivative_sha256"], check["confidence"]):
        return "page_changed"
    if not console_ocr.complete_text(row) or _sha(row["text"].encode("utf-8")) != check["text_sha256"]:
        return "text_changed"
    # The text file the model was given must still be the exported text, byte for byte.
    text = folder / (Path(check["image"]).name[:-len(".png")] + ".txt")
    if not text.is_file() or _sha(text.read_bytes()) != check["text_sha256"]:
        return "text_file_changed"
    image = folder / Path(check["image"]).name
    if not image.is_file() or _sha(image.read_bytes()) != check["image_sha256"]:
        return "image_changed"
    return None


def _valid(check):
    """Every field ``record`` reads, checked for every page before anything is journaled."""
    return (isinstance(check, dict) and check.get("verdict") in VERDICTS and isinstance(check.get("reason"), str)
            and bool(check["reason"].strip()) and console_ocr.PAGE_ID.fullmatch(str(check.get("id"))) is not None
            and all(isinstance(check.get(k), str) and SHA.fullmatch(check[k])
                    for k in ("derivative_sha256", "image_sha256", "text_sha256"))
            and "confidence" in check and (check["confidence"] is None or type(check["confidence"]) in (int, float))
            and isinstance(check.get("image"), str) and check["image"].endswith(".png"))


def record(checks_path, export_root, decisions_dir, apply=False):
    """-> list of (outcome, page id, detail). Outcomes: JOURNALED / WOULD_JOURNAL / DOUBT / REFUSED. Every page is decided
    before the first journal line is written."""
    doc = json.loads(Path(checks_path).read_text())
    scope, model = doc.get("scope"), doc.get("model")
    if (doc.get("schema") != SCHEMA or scope not in ocr_review.MODEL_CHECK_SCOPES or not isinstance(model, str)
            or not MODEL.fullmatch(model) or not isinstance(doc.get("pages"), list)):
        raise ValueError("checks_invalid")
    if not all(_valid(check) for check in doc["pages"]):
        raise ValueError("checks_invalid")
    pin, rows = _rows(export_root, decisions_dir)
    actor = "model:%s/%s" % (model, scope)
    results, confirm = [], []
    for check in doc["pages"]:
        if check["verdict"] == "DOUBT":
            results.append(("DOUBT", check["id"], check["reason"]))
            continue
        row = rows.get(check["id"])
        code = "not_waiting" if row is None else _refusal(check, row, scope, Path(checks_path).parent)
        if row is None or code:
            results.append(("REFUSED", check["id"], code))
            continue
        confirm.append((check, row))
    for check, row in confirm:
        if apply:
            value = cj._canon({"confidence": row["confidence"], "derivative_sha256": row["derivative_sha256"]})
            cj.append(str(decisions_dir), pin, actor, ROUTE, "ocr_confirm", check["id"], None, value)
        results.append(("JOURNALED" if apply else "WOULD_JOURNAL", check["id"], check["reason"]))
    return results


# ---- AGE-2758: the correction pass (G 12-10 09:5x card A: "Let the model correct the scanned text from the page image; a
# second model double-checks; recorded as model-corrected with your OK"). No model is called here either: the corrector
# writes <stem>.corrected.txt next to each DOUBT page's image, ``correct`` binds those files, a different model's verdicts
# are bound by ``verify``, and ``record-corrections`` journals ``ocr_correct`` for the pages that passed.
CORRECT_SCHEMA = "ocr-model-correct-v1"
CORRECTIONS = "corrections.json"
CORRECT_ACTION = "ocr_correct"
SESSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,95}")


def _who(model, session):
    if not (isinstance(model, str) and MODEL.fullmatch(model) and isinstance(session, str) and SESSION.fullmatch(session)):
        raise ValueError("model_or_session_invalid")
    return {"model": model, "session": session}


def _corrected_name(check):
    return Path(check["image"]).name[:-len(".png")] + ".corrected.txt"


def _write_new(path, doc):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)  # never over an earlier pass
    with os.fdopen(fd, "w") as stream:
        stream.write(json.dumps(doc, indent=1, sort_keys=True) + "\n")


def correct(checks_path, model, session):
    """Bind the corrector's transcriptions of the DOUBT pages in ``checks.json`` -> (corrections doc, ids without one)."""
    corrector = _who(model, session)
    doc = json.loads(Path(checks_path).read_text())
    if (doc.get("schema") != SCHEMA or doc.get("scope") not in ocr_review.MODEL_CHECK_SCOPES
            or not isinstance(doc.get("pages"), list) or not all(_valid(c) for c in doc["pages"])):
        raise ValueError("checks_invalid")
    if doc["scope"] in ocr_review.CHECK_ONLY_SCOPES:
        raise ValueError("scope_is_check_only")
    folder, pages, missing = Path(checks_path).parent, [], []
    for check in doc["pages"]:
        if check["verdict"] != "DOUBT":
            continue
        path = folder / _corrected_name(check)
        if not path.is_file():
            missing.append(check["id"])
            continue
        text = path.read_bytes().decode("utf-8")
        code = ocr_review.text_refusal(text)
        if code:
            raise ValueError("%s: %s" % (code, check["id"]))
        pages.append({k: check[k] for k in ("id", "derivative_sha256", "confidence", "image", "image_sha256", "text_sha256")}
                     | {"corrected": path.name, "corrected_sha256": _sha(text.encode()), "verdict": None, "reason": None})
    if not pages:
        raise ValueError("no_corrected_page")
    out = {"schema": CORRECT_SCHEMA, "scope": doc["scope"], "export_name": doc.get("export_name"), "corrector": corrector,
           "verifier": None, "pages": pages}
    _write_new(folder / CORRECTIONS, out)
    return out, missing


def _distinct(doc):
    """The verifier is a different model in a different session from the corrector (G: "a second model double-checks")."""
    a, b = doc.get("corrector"), doc.get("verifier")
    if not (isinstance(a, dict) and isinstance(b, dict)):
        raise ValueError("corrections_invalid")
    _who(a.get("model"), a.get("session")), _who(b.get("model"), b.get("session"))
    if a["model"].lower() == b["model"].lower() or a["session"] == b["session"]:
        raise ValueError("verifier_not_independent")


def verify(corrections_path, verdicts_path, model, session):
    """Bind a different model's MATCH / DOUBT verdict (and one-line reason) for every corrected page, once."""
    doc = json.loads(Path(corrections_path).read_text())
    if doc.get("schema") != CORRECT_SCHEMA or doc.get("verifier") is not None or not isinstance(doc.get("pages"), list):
        raise ValueError("corrections_invalid")
    doc["verifier"] = _who(model, session)
    _distinct(doc)
    verdicts = json.loads(Path(verdicts_path).read_text())
    if not isinstance(verdicts, dict) or set(verdicts) != {p.get("id") for p in doc["pages"]}:
        raise ValueError("verdicts_must_cover_every_page")
    for page in doc["pages"]:
        given = verdicts[page["id"]]
        if not (isinstance(given, dict) and given.get("verdict") in VERDICTS and isinstance(given.get("reason"), str)
                and given["reason"].strip()):
            raise ValueError("verdicts_invalid")
        page["verdict"], page["reason"] = given["verdict"], given["reason"].strip()
    tmp = Path(corrections_path).with_name(CORRECTIONS + ".new")
    _write_new(tmp, doc)
    os.replace(tmp, corrections_path)
    return doc


def _valid_correction(page):
    return (_valid(page) and isinstance(page.get("corrected"), str) and page["corrected"] == _corrected_name(page)
            and isinstance(page.get("corrected_sha256"), str) and SHA.fullmatch(page["corrected_sha256"]) is not None)


def record_corrections(corrections_path, export_root, decisions_dir, apply=False):
    """-> list of (outcome, page id, detail). JOURNALED / WOULD_JOURNAL a verified MATCH; DOUBT goes to G (image + text);
    REFUSED otherwise. The whole file is checked before the first journal line."""
    doc = json.loads(Path(corrections_path).read_text())
    scope = doc.get("scope")
    if (doc.get("schema") != CORRECT_SCHEMA or scope not in ocr_review.MODEL_CHECK_SCOPES
            or not isinstance(doc.get("pages"), list) or not all(_valid_correction(p) for p in doc["pages"])):
        raise ValueError("corrections_invalid")
    if scope in ocr_review.CHECK_ONLY_SCOPES:
        raise ValueError("scope_is_check_only")
    _distinct(doc)
    corrector, verifier = doc["corrector"]["model"], doc["verifier"]["model"]
    folder = Path(corrections_path).parent
    pin, rows = _rows(export_root, decisions_dir)
    results, journal = [], []
    for page in doc["pages"]:
        if page["verdict"] == "DOUBT":
            results.append(("DOUBT", page["id"], "%s | image %s | corrected %s" % (page["reason"], page["image"],
                                                                                   page["corrected"])))
            continue
        row = rows.get(page["id"])
        code = "not_waiting" if row is None else _refusal(page, row, scope, folder)
        text = None
        if code is None:
            path = folder / page["corrected"]
            raw = path.read_bytes() if path.is_file() else None
            if raw is None or _sha(raw) != page["corrected_sha256"]:
                code = "corrected_file_changed"
            else:
                text = raw.decode("utf-8")
                code = ocr_review.correction_refusal(text, corrector, verifier)
        if code:
            results.append(("REFUSED", page["id"], code))
            continue
        journal.append((page, row, text))
    for page, row, text in journal:
        if apply:
            value = cj._canon({"confidence": row["confidence"], "derivative_sha256": row["derivative_sha256"],
                               "corrected_text": text, "corrected_sha256": page["corrected_sha256"],
                               "verifier_model": verifier})
            cj.append(str(decisions_dir), pin, "model:%s/%s" % (corrector, scope), ROUTE, CORRECT_ACTION, page["id"],
                      None, value)
        results.append(("JOURNALED" if apply else "WOULD_JOURNAL", page["id"], page["reason"]))
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    sub = parser.add_subparsers(dest="command", required=True)
    prep = sub.add_parser("prepare")
    prep.add_argument("--export-root", required=True, type=Path)
    prep.add_argument("--scope", required=True, choices=sorted(ocr_review.MODEL_CHECK_SCOPES))
    prep.add_argument("--pdf", required=True, action="append", type=Path)
    prep.add_argument("--out", required=True, type=Path)
    rec = sub.add_parser("record")
    rec.add_argument("--checks", required=True, type=Path)
    rec.add_argument("--export-root", required=True, type=Path)
    rec.add_argument("--decisions-dir", required=True, type=Path)
    rec.add_argument("--apply", action="store_true")
    cor = sub.add_parser("correct")
    cor.add_argument("--checks", required=True, type=Path)
    cor.add_argument("--model", required=True)
    cor.add_argument("--session", required=True)
    ver = sub.add_parser("verify")
    ver.add_argument("--corrections", required=True, type=Path)
    ver.add_argument("--verdicts", required=True, type=Path)
    ver.add_argument("--model", required=True)
    ver.add_argument("--session", required=True)
    rc = sub.add_parser("record-corrections")
    rc.add_argument("--corrections", required=True, type=Path)
    rc.add_argument("--export-root", required=True, type=Path)
    rc.add_argument("--decisions-dir", required=True, type=Path)
    rc.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            doc = prepare(args.export_root, args.scope, args.pdf, args.out)
            print("PREPARED %d pages from %s in %s" % (len(doc["pages"]), doc["export_name"], args.out))
            for ident in doc["skipped"]:
                print("SKIPPED %s not_waiting_with_full_text" % ident)
            return 0
        if args.command == "correct":
            doc, missing = correct(args.checks, args.model, args.session)
            print("CORRECTIONS %d pages by %s in %s" % (len(doc["pages"]), args.model, args.checks.parent / CORRECTIONS))
            for ident in missing:
                print("NO_CORRECTION %s" % ident)
            return 0
        if args.command == "verify":
            doc = verify(args.corrections, args.verdicts, args.model, args.session)
            for page in doc["pages"]:
                print("%s %s %s" % (page["verdict"], page["id"], page["reason"]))
            return 0
        if args.command == "record-corrections":
            results = record_corrections(args.corrections, args.export_root, args.decisions_dir, args.apply)
        else:
            results = record(args.checks, args.export_root, args.decisions_dir, args.apply)
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError, snap.SnapshotError,
            console_ocr.OcrPagesError, cj.JournalError) as error:
        print("ocr_model_check_refused: %s" % (getattr(error, "code", None) or error), file=sys.stderr)
        return 1
    for outcome, ident, detail in results:
        print("%s %s %s" % (outcome, ident, detail))
    return 1 if any(r[0] == "REFUSED" for r in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
