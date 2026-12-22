#!/usr/bin/env python3
"""Bring one old backup set (records-backup-v2) into the daily backup, once per set (docs/RECORDS-DAILY-BACKUP.md).

  import_backup_v2.py --into DIR --set DIR/set-<utc> --floor BYTES

The old folder is only read. Its manifest must have the digest in DIR/backup-digests.jsonl, every file the hash in the
manifest. Appends one row, marked "imported": BACKUP_IMPORTED, or BACKUP_GAPS when the old set was not whole. Writes DIR-alerts/outside.txt,
the legacy folders, only when there is none.
"""
import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from campaign_tool.records import daily_backup as daily  # noqa: E402
from campaign_tool.records.recovery.records_profile import PIPELINE  # noqa: E402

# Folders that hold records although the old way called them legacy: the engine reads or writes them.
RECORDS = {"outbox", "mail-history", "agency-asks", "agency-events", "followup-coverage"}


def listed(old, into):
    raw = (old / "manifest.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != daily.trusted_digest(into / daily.DIGESTS, str(old)):
        raise daily.BackupError("list_changed")
    return json.loads(raw)


def bring(old, into, floor, manifest, state):
    project, store, files = manifest["roots"][0], daily.Store(into, floor), {}
    for row in manifest["files"]:
        if not store.path(row["sha256"]).exists():
            if store.copy(old / row["path"], store.stage / "one") != (row["sha256"], row["bytes"]):
                raise daily.BackupError("object_damaged:" + row["sha256"][:12])
            store.seal(store.stage / "one")
        files[row["source"].removeprefix(project + "/")] = (row["sha256"], row["bytes"], 0o600)  # the old list has no modes
    left = {row["source"].removeprefix(project + "/"): row["reason"] for row in manifest["excluded"]}
    outside = sorted(key for key, why in left.items() if why == "out_of_scope_legacy" and not key.startswith("/")
                     and key not in PIPELINE | RECORDS)
    if not (state / daily.OUTSIDE).exists():
        draft = state / (daily.OUTSIDE + ".new")  # not in the stage: the two folders are two mounts in the container
        draft.write_text("".join(key + "\n" for key in outside), errors="surrogateescape")
        os.replace(draft, state / daily.OUTSIDE)
    gaps = {}
    gaps.update([(key, "missing") for key, _ in daily.unmet(project, files, gaps, store.path)])
    name = old.name + ".json"
    trusted = store.commit(name, project=project, at=old.name[4:], outside=outside, gaps=gaps, files=files, new_kinds=[],
                           skipped={key: (why, 1) for key, why in left.items()})
    row = daily.row_of(store, name, trusted)
    return {**row, "code": "BACKUP_IMPORTED"} if row["code"] == "BACKUP_OK" else row


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    for name, kind in (("--into", str), ("--set", str), ("--floor", int)):
        parser.add_argument(name, required=True, type=kind)
    args = parser.parse_args(argv)
    into, old = Path(os.path.abspath(args.into)), Path(os.path.abspath(args.set))
    try:
        manifest = listed(old, into)
        project = os.path.realpath(manifest["roots"][0])
    except Exception as error:  # noqa: BLE001 - codes only, as in daily.logged; no row in the log, which could lie in the project
        print(json.dumps({"code": "BACKUP_FAILED:" + daily.code_of(error)}))
        return 1
    row = daily.logged(into, lambda state: bring(old, into, args.floor, manifest, state), project, imported=True)
    return int(row["code"] != "BACKUP_IMPORTED")


if __name__ == "__main__":
    sys.exit(main())
