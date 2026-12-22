# Backup, verify and restore

The records project is backed up by `python3 -m campaign_tool.records backup` ([operations](RECORDS-BACKUP-OPERATIONS.md)). This page is about the private Flock store.

## Flock store

`tools/flock_backup.py` archives the private flock store (outside the repo): the regular files
under `agencies/` and `regions/`, and `LAW.csv`. Symlinks are never followed; they, dot-files
(`.monitor.lock`, `.*.tmp`) and any other root entry are skipped and counted in the manifest
(`skipped_links`, `skipped_hidden`, `skipped_other`). An uncompressed PAX tar (`manifest.json`
first with `kind: "flock-store"`, members 0600 uid/gid 0); local files only, no upload or encryption.

```
python3 tools/flock_backup.py create STORE --out FILE.tar
python3 tools/flock_backup.py verify FILE.tar [--manifest-sha256 HEX]
python3 tools/flock_backup.py restore FILE.tar --into EMPTY_OR_ABSENT_DIR
python3 tools/flock_backup.py restore FILE.tar --into EMPTY_OR_ABSENT_DIR --agency SLUG
python3 tools/flock_backup.py diff FILE.tar --store STORE [--manifest-sha256 HEX]
python3 tools/flock_backup.py list FILE.tar [--manifest-sha256 HEX] [--json]   # verify, then files/bytes per agency, regions, LAW.csv
```

`create` refuses a store inside the repo and an `--out` that exists or lies in the store or repo; it
writes a temp file, verifies it, then links it into place, leaving nothing on failure. Record the
printed `manifest_sha256` elsewhere. `verify` and `restore` name each bad member and exit 1; `restore` verifies first, never overwrites, extracts 0700/0600 and
re-hashes on disk. Their output is counts only; file names appear only in errors. `diff` verifies the archive
first (a bad one stops, exit 1, no diff), then prints JSON naming store files `added`, `removed` or
`changed` (sha256 or size) since it, each capped at 200 (rest under `more`), plus `unchanged` and
`store_skipped`; names only, nothing written. Exit 0 when `current`, 3 on drift (a new backup is due).
`restore --agency SLUG` still verifies the whole archive first (a bad member anywhere refuses it), then extracts and
re-hashes only `agencies/SLUG/` and prints `restored agency=SLUG files=N bytes=M`; an agency not in the archive exits 1
and creates nothing. It never writes into a live store: copy the restored folder back by hand.

## Limits and cautions

Member limit 2 GiB and 200,000 members. The archive contains private records, so treat it as the most sensitive file the campaign produces:
encrypt it (`age` or GPG), store it off the provider, verify after copying, and test a
restore into a scratch directory before relying on it. Backups are not a publication path
and never go into the public site.
