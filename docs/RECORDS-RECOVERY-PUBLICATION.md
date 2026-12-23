# Bounded selected-file recovery

This slice provides selected-file backup/restore. It does not deploy, activate a
runtime, send mail, run a schedule or process the backlog.

## Recovery

`recovery.backup.backup(destination, entries)` takes explicit private entries with
`category`, `name`, and `source`. Categories are originals, ledger, rules, receipts;
one or more of each and exactly one SQLite ledger are required in this bounded
slice. Names are single safe filename components. All directories/files are created
exclusively; existing outputs and originals are never replaced. Output directories
are owner-only, finished files read-only. Every source path component is opened
without following symlinks, and regular-file metadata is checked during streaming.
Hashes are SHA-256; files stream in 1 MiB chunks. Limits: 120,000 selected files,
256 MiB per file, 32 GiB total, 64 MiB manifest. Exceeding a bound fails, never silently
omits an entry. This is not yet a whole-corpus backup service.

The ledger is copied using SQLite's online backup API, including committed WAL
state, with a 30-second bound and quick_check. Its snapshot bytes, not an unstable
hash of the live source file, are hashed. The original live database is not changed
by the backup API. Snapshot paths are private. The ledger/sidecar can retain SQLite
read-lock/WAL bookkeeping, but no application service is started or stopped.

The canonical JSON manifest is written last. Its exact SHA-256 is returned and must
be retained separately through a trusted owner/storage channel. A manifest alongside
a checksum invented by an attacker is not a trust anchor. `restore(source, into,
manifest_sha256=trusted_hash)` verifies that anchor, manifest identities, each streamed
file hash/size and isolated destination. Missing, modified, symlinked or oversized
files fail closed. No success receipt exists for an interrupted restore. Partial
outputs are retained for diagnosis; retry must use a fresh directory. Restore never
executes restored content, calls a site adapter, sends, deploys or activates jobs.
No original deletion or overwrite is involved.

Remaining recovery work: canonical WP1 referential reconciliation across a coherent
snapshot of all selected files, model/rule version inventory, encrypted/off-host
storage, retention and automated restore scheduling. Individual immutable files plus
a consistent SQLite snapshot are proven here; concurrent multi-file campaign-wide
transactional consistency is not. The manifest explicitly says selected scope.

Tests: `python -B -m unittest tests.records.test_recovery -v`.
