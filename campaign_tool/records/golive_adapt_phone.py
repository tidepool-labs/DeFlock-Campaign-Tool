"""Derive stage A6 (phone signing) evidence from a copied console export, its run report and the decision journal.

Read-only. A6 passes only when everything A5 requires holds (``golive_adapt_decisions``: the export manifest is bound
to the run report, the applied ids and the APPLIED outcomes agree, the recorded approval anchor is ok) and at least one
APPLIED entry is a ``phone_approve`` entry of the copied decision journal. ``console_journal.read`` checks every entry
id against its bytes. decisions-apply records a phone approval only after ``phone_approval.verify_tap`` accepted the
tap against the root-owned trust file, so an APPLIED ``phone_approve`` entry is a phone signature the live project
accepted. Output and codes never carry journal ids, taps, signatures or decision text. Machine-valid, not accepted.
"""

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import console_apply, console_export as ce, console_journal, console_snapshot as snap, golive_evidence
from . import golive_adapt_decisions as decisions, golive_adapt_export as export

NONE_APPLIED = "PHONE_NONE_APPLIED"
JOURNAL_INVALID = "PHONE_JOURNAL_INVALID"


def _phone_applied(manifest, journal):
    """True when an id the manifest lists as applied is a phone_approve entry of the journal."""
    applied = set(manifest["applied_journal_ids"])  # the A5 check already proved a list of unique strings
    return any(entry["entry_id"] in applied for entry in console_journal.read(journal)
               if entry.get("action") == console_apply.PHONE_APPROVE)


def records(export_root, run_report, journal, now):
    """Return the one A6 row. Raise ValueError if neither the manifest nor the run report can be read."""
    row = decisions.records(export_root, run_report, now)
    codes = list(row["codes"])
    if not codes:  # A5 passed: the manifest is bound, consistent and has at least one APPLIED entry
        raw, manifest = export._manifest(export_root, now)
        if raw is None or row["source"] != {"schema": ce.SCHEMA, "sha256": hashlib.sha256(raw).hexdigest(),
                                            "name": ce.MANIFEST}:
            raise ValueError("export changed while reading")  # never bind the journal to another generation
        try:
            phone = _phone_applied(manifest, journal)
        except (OSError, console_journal.JournalError, snap.SnapshotError):
            codes.append(JOURNAL_INVALID)
        else:
            if not phone:
                codes.append(NONE_APPLIED)
    row = {**row, "stage": "A6", "result": "fail" if codes else "pass", "codes": codes}
    golive_evidence.validate(row)
    return row


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--export-root", type=Path, required=True)
    parser.add_argument("--run-report", type=Path, required=True)
    parser.add_argument("--journal", type=Path, required=True, help="the console's --decisions-dir (read only)")
    parser.add_argument("--json", action="store_true",
                        help="print the evidence row as a one-row JSON array (the input golive_record live takes)")
    args = parser.parse_args(argv)
    try:
        row = records(args.export_root, args.run_report, args.journal, datetime.now(timezone.utc))
    except (OSError, ValueError, RecursionError):
        print(decisions.BAD_INPUT, file=sys.stderr)
        return 2
    print(json.dumps([row]) if args.json else " ".join([row["stage"], row["result"], *row["codes"]]))
    return 0 if row["result"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
