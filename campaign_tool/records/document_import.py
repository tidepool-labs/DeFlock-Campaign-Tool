"""``records document-import``: intake-only standalone document drop (DOC-IMPORT-1).

Preserves one read-only flat PDF/XLSX/CSV drop through the existing route (``intake.document_drop.ingest`` and the
canonical documents backend, docs/RECORDS-DOCUMENT-DROP.md), then stops: no stage advance, no model, no mail, no
OCR. Each new original gets its stage rows (preserve done, the rest pending), so the scheduled ``run_stages``
pipeline extracts it on its next run, as it does for every other preserved original.

``records run --unattended --documents`` cannot serve a live project whose persistent unattended-safety state
(``ledger_meta`` ``unattended-safety-v1``) holds: every entry is deferred and nothing is preserved. That hold guards
the unattended stage advance, which this command never starts. This command neither reads nor writes that state: a
run-scoped safety stops at the first fault (no further entry is attempted) and persists nothing. Bounds, read-only
input, exact manifest, owner checks, receipts, progress cursor and root lock are the document route's own.

Exit 0: every manifest entry preserved or replayed. 3: incomplete (a failure or deferral; nothing is retried here).
2: refused before intake (usage, unreadable input or manifest mismatch, root locked).
"""
import argparse
import json
from pathlib import Path
import sys

from .intake.document_drop import Rejected, ingest, snapshot
from .run import Pipeline, RunError, root_lock

SCHEMA = "records-document-import-v1"
DESCRIPTION = "Intake-only standalone document drop; no stage advance (DOC-IMPORT-1)."


class RunScopedSafety:
    """The interface ``document_drop.ingest`` uses (begin/finish/stop/stopped), held only in memory."""

    def __init__(self, limit=200):
        self.limit, self.attempted, self.active, self.hold = limit, 0, None, None

    @property
    def stopped(self):
        return self.hold is not None

    def stop(self, code):
        self.hold = self.hold or str(code)

    def begin(self, phase, identity):
        if self.stopped or phase != "intake" or self.active is not None or self.attempted >= self.limit:
            return False
        self.attempted += 1
        self.active = identity
        return True

    def finish(self, outcome="success", code=None, originals=()):
        if self.active is None:
            raise ValueError("invalid_safety_outcome")
        self.active = None
        if outcome != "success":
            self.stop(code or "fault")


def run_import(root, documents, manifest_sha256, *, account="local"):
    if not (Path(root) / "ledger.sqlite").is_file():
        raise RunError("root_ledger_missing")  # never create a fresh root by mistake
    pipeline = Pipeline(root, account=account)
    safety = RunScopedSafety()
    setattr(pipeline, "safety", safety)  # ingest() uses pipeline.safety when present
    with root_lock(pipeline.root.path):
        intake = ingest(pipeline, documents, manifest_sha256)
    complete = (not intake["failures"] and intake["deferred"] == 0
                and len(intake["preserved"]) + len(intake["replayed"]) == intake["documents"] - intake["cursor_start"])
    return {"schema": SCHEMA, "status": "completed" if complete else "incomplete", "run_id": pipeline.run_id,
            "manifest_sha256": intake["manifest_sha256"], "documents": intake["documents"],
            "cursor_start": intake["cursor_start"], "cursor_next": intake["cursor_next"],
            "preserved": intake["preserved"], "replayed": intake["replayed"], "failures": intake["failures"],
            "deferred": intake["deferred"], "safety_hold": safety.hold}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="records document-import", description=DESCRIPTION)
    parser.add_argument("--root", required=True, help="private records root (the live project's processing-v1)")
    parser.add_argument("--documents", required=True, help="read-only owner-only flat PDF/XLSX/CSV drop")
    parser.add_argument("--document-manifest-sha256", required=True,
                        help="from `records document-manifest --documents DIR`")
    parser.add_argument("--account", default="local")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        report = run_import(args.root, args.documents, args.document_manifest_sha256, account=args.account)
    except (RunError, Rejected, ValueError, OSError) as error:
        code = error.args[0] if isinstance(error, RunError) and error.args else "document_import_refused"
        print(json.dumps({"schema": SCHEMA, "status": "refused", "code": str(code)}, sort_keys=True))
        return 2
    if args.json:
        print(json.dumps(report, sort_keys=True))
    else:
        print(f"records document-import: {report['status']}; preserved {len(report['preserved'])}, replayed "
              f"{len(report['replayed'])}, failures {len(report['failures'])}, deferred {report['deferred']}")
    return 0 if report["status"] == "completed" else 3


def manifest_main(argv=None):
    """``records document-manifest``: count, size and manifest hash of a drop, or one fixed refusal that names no path."""
    parser = argparse.ArgumentParser(prog="records document-manifest", description="Hash a document drop; writes nothing.")
    parser.add_argument("--documents", required=True, help="owner-only flat PDF/XLSX/CSV drop")
    args = parser.parse_args(argv)
    try:
        drop = snapshot(args.documents)
    except Exception:
        print(json.dumps({"schema": 1, "status": "invalid_state", "quiescent": False, "healthy": False, "cards": 0}, sort_keys=True))
        return 30
    print(json.dumps({"schema": 1, "status": "document_manifest", "sha256": drop["sha256"], "documents": drop["documents"],
                      "bytes": drop["bytes"]}, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
