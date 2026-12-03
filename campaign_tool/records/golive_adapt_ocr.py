"""Derive stage 6 (OCR) live evidence: OCR receipts enrolled during one finished records run.

The run report's ``ocr.pages_ocr`` is a cumulative ledger snapshot (golive_stages HISTORICAL_OCR), so it never proves
OCR in a run. The per-run proof is in the extraction ledger: an ``extraction_adapter_imports`` row created inside the
run's [started_at, finished_at] window whose manifest carries the OCR closure (``ocr_closure_version`` plus, for every
receipt, the complete receipt + asset set with digests). Enrollment refuses an unverified receipt before that row is
written (``extraction_ledger._bind_ocr_receipts``) and the table is append-only, so an in-window row is the engine's
own verified, run-bound OCR. With ``--evidence-root`` the closure bytes are also re-read from the evidence CAS,
re-hashed and re-verified with ``ocr_closure.load_cas_page``.

Refusals (exit 2, no row): OCR_REPORT_UNBOUND (unreadable, invalid, future, test-mode or stub report, or an extract
stage that did not finish), OCR_LEDGER_UNREADABLE, OCR_NO_PAGES_THIS_RUN (idle run, or receipts enrolled only in other
runs' windows - the cumulative-count trap), OCR_RECEIPT_UNVERIFIED (incomplete closure, digest mismatch, unpinned OCR
runtime or a CAS check that fails). The ledger is opened read-only and immutable, so pass a COPY (for example a sealed
console export's ``processing-v1/ledger.sqlite``). A pass is machine-valid metadata, not semantic acceptance of the
OCR text. Output carries counts, ids and codes only, never record text.
"""

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

from . import golive_evidence, ocr_closure, pipeline_health as health
from .golive_adapt_facts import _file, _strict

SCHEMA = "records-ocr-run-binding-v1"
UNBOUND = "OCR_REPORT_UNBOUND"
UNREADABLE = "OCR_LEDGER_UNREADABLE"
NO_PAGES = "OCR_NO_PAGES_THIS_RUN"
UNVERIFIED = "OCR_RECEIPT_UNVERIFIED"
# Report times are whole seconds; an import stamped within the run's last second is still inside the run.
_SLACK = timedelta(seconds=1)
_HEX64 = re.compile(r"[0-9a-f]{64}")


class Refused(ValueError):
    """The first refusal code; no evidence row is written."""


def _when(stamp):
    value = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise ValueError("naive timestamp")
    return value.astimezone(timezone.utc)


def _bound_report(path, now):
    """Return (bytes, report) for a valid, finished, non-test, non-stub run whose extract stage finished."""
    try:
        raw, status = _file(path, health.MAX_JSON_BYTES)
        if status != "ok":
            raise ValueError("run report unreadable")
        report = _strict(raw)
        codes = {item["code"] for item in report["needs_g"]}
        extract = next(stage for stage in report["stages"] if stage["name"] == "extract")
        if (not health._valid_report(report) or health._future(report, now) or report["mode"] == "test"
                or "STUB_STAGE_BACKEND" in codes or extract["status"] not in ("ok", "warn")):
            raise ValueError("run report cannot bind OCR")
        return raw, report
    except (OSError, ValueError, TypeError, KeyError, StopIteration, RecursionError):
        raise Refused(UNBOUND) from None


def _imports(ledger, start, end):
    """In-window imports as [(import_id, original, created_at, manifest_sha256, manifest_json, unit_receipt_ids)]."""
    try:
        path = Path(ledger).resolve(strict=True)
        # immutable=1 never reads a WAL, so a copy with a live sidecar is no snapshot (as store.capture_database).
        if any(Path(str(path) + suffix).exists() and Path(str(path) + suffix).stat().st_size
               for suffix in ("-wal", "-journal")):
            raise OSError("ledger copy is not a checkpointed snapshot")
        uri = "file:" + quote(str(path)) + "?mode=ro&immutable=1"
        con = sqlite3.connect(uri, uri=True)
    except (OSError, sqlite3.Error):
        raise Refused(UNREADABLE) from None
    try:
        rows = []
        for import_id, original, created, manifest_sha, manifest_json in con.execute(
                "SELECT id, original_sha256, created_at, manifest_sha256, manifest_json "
                "FROM extraction_adapter_imports ORDER BY created_at, id"):
            try:
                when = _when(created)
            except (ValueError, TypeError, AttributeError):
                continue  # a zone-less legacy stamp cannot be placed in any run window: never counted
            if start <= when < end:
                rows.append([import_id, original, created, manifest_sha, manifest_json, set()])
        wanted = {row[0]: row for row in rows}
        if wanted:
            for (provenance,) in con.execute("SELECT provenance_json FROM units WHERE provenance_json LIKE ?",
                                             ("%ocr_receipt_ids%",)):
                value = json.loads(provenance)
                row = wanted.get(value.get("extraction_import_id")) if isinstance(value, dict) else None
                if row is not None:
                    row[5].update(value.get("ocr_receipt_ids") or [])
        return rows
    except (sqlite3.Error, ValueError, TypeError, AttributeError):
        raise Refused(UNREADABLE) from None
    finally:
        con.close()


def _closure(manifest, receipt_id):
    names = ["ocr_receipt:" + receipt_id] + ["ocr_asset:" + receipt_id + ":" + name for name in ocr_closure.NAMES]
    refs = manifest["artifacts"]
    if any(not isinstance(refs.get(name), dict) or not _HEX64.fullmatch(str(refs[name].get("sha256"))) for name in names):
        raise Refused(UNVERIFIED)
    return {name: refs[name]["sha256"] for name in names}


def _cas_check(evidence_root, subject, receipt_id, digests):
    """Re-read every closure blob from the evidence CAS, re-hash it and run the engine's own page verifier."""
    artifacts = {}
    for name, digest in digests.items():
        raw, status = _file(str(Path(evidence_root) / digest), ocr_closure.MAX_FILE)
        if status != "ok" or hashlib.sha256(raw).hexdigest() != digest:
            raise Refused(UNVERIFIED)
        artifacts[name] = raw
    try:
        receipt = json.loads(artifacts["ocr_receipt:" + receipt_id])
        page = receipt["locator"]["page"]
        loaded = ocr_closure.load_cas_page(artifacts, subject, page, receipt_id)
    except (ValueError, TypeError, KeyError, OSError, RecursionError):
        raise Refused(UNVERIFIED) from None
    if loaded.get("receipt_sha256") != digests["ocr_receipt:" + receipt_id]:
        raise Refused(UNVERIFIED)


def assess(ledger, run_report, now, evidence_root=None):
    """Return (row, counts) for a run with verified in-window OCR receipts, else raise Refused(code)."""
    now = (now if now.tzinfo else now.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    report_bytes, report = _bound_report(run_report, now)
    start, end = _when(report["started_at"]), _when(report["finished_at"]) + _SLACK
    bound = []
    for import_id, subject, created, manifest_sha, manifest_json, unit_ids in _imports(ledger, start, end):
        try:
            manifest = json.loads(manifest_json)
            artifacts = manifest["artifacts"]
            receipt_ids = sorted(name.split(":", 1)[1] for name in artifacts if name.startswith("ocr_receipt:"))
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            raise Refused(UNVERIFIED) from None
        if not receipt_ids and not unit_ids:
            continue  # a native-only document enrolled in this run: not OCR
        if (hashlib.sha256(manifest_json.encode("utf-8")).hexdigest() != manifest_sha
                or manifest.get("ocr_closure_version") != ocr_closure.VERSION or not receipt_ids
                or not unit_ids <= set(receipt_ids) or manifest.get("original_sha256") != subject
                or "ocr_runtime_version_unverified" in (manifest.get("gaps") or [])):
            raise Refused(UNVERIFIED)
        for receipt_id in receipt_ids:
            digests = _closure(manifest, receipt_id)
            if evidence_root is not None:
                _cas_check(evidence_root, subject, receipt_id, digests)
        bound.append({"import_id": import_id, "manifest_sha256": manifest_sha, "receipt_ids": receipt_ids})
    if not bound:
        raise Refused(NO_PAGES)
    verification = "cas" if evidence_root is not None else "enrolled"
    binding = {"schema": SCHEMA, "run_id": report["run_id"],
               "run_report_sha256": hashlib.sha256(report_bytes).hexdigest(),
               "imports": bound, "verification": verification}
    digest = hashlib.sha256(json.dumps(binding, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    row = {"schema": "records-golive-evidence-v1", "stage": "6", "kind": "live", "result": "pass",
           "recorded_at": now.isoformat(timespec="seconds").replace("+00:00", "Z"),
           "engine": None, "actor": "pipeline", "codes": [],
           "source": {"schema": SCHEMA, "sha256": digest, "name": Path(run_report).name}}
    golive_evidence.validate(row)
    receipts = sum(len(item["receipt_ids"]) for item in bound)
    counts = {"run_id": report["run_id"], "ocr_documents": len(bound), "ocr_receipts": receipts,
              "verified": receipts, "verification": verification}
    return row, counts


def main(argv=None):
    parser = argparse.ArgumentParser(description="Derive stage 6 live evidence from run-bound OCR receipts.",
                                     allow_abbrev=False)
    parser.add_argument("--ledger", type=Path, required=True, help="a COPY of processing-v1/ledger.sqlite")
    parser.add_argument("--run-report", type=Path, required=True)
    parser.add_argument("--evidence-root", type=Path, help="optional evidence CAS: re-verify every closure byte")
    parser.add_argument("--json", action="store_true", help="print a JSON array with the one evidence row")
    args = parser.parse_args(argv)
    try:
        row, counts = assess(args.ledger, args.run_report, datetime.now(timezone.utc), args.evidence_root)
    except Refused as refused:
        print(refused.args[0], file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps([row]))
    else:
        print("6", "live", "pass", "-", *(f"{key}={value}" for key, value in counts.items()), sep="\t")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
