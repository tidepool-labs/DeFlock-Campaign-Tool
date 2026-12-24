# Records backup operations (backup_v2 profile and adapter)

`records backup` and `records backup-verify` wrap the `backup_v2` library with a reviewed profile of the records project
layout. Output is codes and counts only. The adapter writes nothing off-box, deletes nothing and never treats
`run-records.lock` as quiescence. The attended writer procedure that produces the evidence is added by DFGL-12B.

## Commands

- `records backup --check-profile --project P [--explain]` prints coverage counts as one JSON line (files per role,
  excluded per class, totals against the limits, `out_of_scope_legacy`, `referenced_outside_set`, `absent_roles`,
  `root_owner`, `extra_roots`, `missing_roles`) followed by plain lines: `out_of_scope_legacy: files N, bytes B`,
  `referenced_outside_set: N`, `absent_roles: <role> source_absent, ...` (or `none`), `root_owner: caller|other` and,
  when a declared off-project root exists, `extra_roots: N, owner other N, included files N, bytes B`. It exits 1 on
  `PROFILE_INCOMPLETE`, `LIMIT_ENTRIES`, `LIMIT_BYTES` or `REFERENCED_OUTSIDE_SET`. It writes nothing. `--explain` adds
  one line per unclassified family, `unclassified: <pattern> files N, bytes B`, and one per referenced path outside the
  set, `referenced_outside: <role> <pattern> refs N`. A pattern is the path relative to P with every hash-like, run,
  temporary or numeric component collapsed (`<sha>`, `<run>`, `<tmp>`, `<hh>`, `<n>`); a path in a declared root shows
  `<extra-root-N>/` and its collapsed path there; any other path off P shows only `<off-project>/` and its last three
  collapsed components. Names and counts only, never contents. This is how the next layout drift is seen.
- `records backup --project P --into DIR --quiescence FILE [--quiescence-sha256 HEX]` refuses with `QUIESCENCE_REFUSED`
  unless FILE is a fresh (at most 120 s) `records-quiescence-v1` document from `records quiescence-audit` with
  `basis=independent_all_writer_audit`, `all_writers_stopped=true` and `roots` equal to the roots the backup reads: `[P]`
  followed by each declared off-project root that exists (see below), in that order. `--quiescence-sha256` is the
  digest the audit printed; a mismatch (tampered file) is refused. DIR must be outside P. A set is written to
  `DIR/set-<utc>` and `{set, manifest_sha256, evidence_sha256, at}` is appended to `DIR/backup-digests.jsonl` (0600).
- `records backup-verify --set DIR/set-... --digests FILE` verifies the set against the digest recorded for it. Keep a copy
  of `backup-digests.jsonl` apart from the sets; a list stored beside a tampered set proves nothing.

## Scope: the pipeline stores only

`records backup` covers the records pipeline stores only. The top-level entries of P it walks are `processing-v1`,
`portal-queue-v1`, `run-outputs`, `approvals`, `site-changes`, `public-packets.json`, `public-packets.jsonl`,
`public-packets.lock`, `public-packets.KILL`, `run-report.json`, `run.lock`, `.t12-sandbox-v1` and
`.adoption-config-live-v1.json`, plus any credential-named entry (walked so it is classified `credential`). Every other
top-level entry of P is the legacy tree (analysis-pipeline-*, operations, research-*, received*, productions, ...). It
is out of scope: never entered or opened by the backup, counted by `--check-profile` (`out_of_scope_legacy`, lstat
only) and recorded in each set's manifest as an `out_of_scope_legacy` exclusion. **The legacy tree is not in any
records backup set. It is covered by the operator's archive (tar) under E-030.**

A file a ledger row references is not legacy for this purpose. Every path the closure queries name (originals
`storage_path`, adapter receipts, intake preservations, portal versions, original resolutions) must be an included
store; any that is not (off P, in the legacy tree, or missing) is counted as `referenced_outside_set` and both
`--check-profile` and `records backup` refuse with `REFERENCED_OUTSIDE_SET`. Originals with no `storage_path` (legacy
declarations with no stored bytes) are no reference. The profile also counts the derived files an extraction import
names (its manifest's artifacts and `units.derived_path`): each must be an included store too.

### Declared off-project store roots (Q1a)

Some admitted records were stored outside P before the pipeline stores existed. `records_profile.EXTRA_ROOTS` is the
fixed, reviewed list of those store directories, relative to the caller's home directory (read from the password
database, never from the environment or a ledger value):

- `deflock-private-artifacts/records-project-retained-v1/cas` (retained CAS)
- `deflock-private-artifacts/records-project-retained-v1/evidence` (retained evidence)
- `deflock-preservation-extraction-20261013-v1/live-evidence-v1` and `.../live-remaining-evidence-v1`
  (preservation-extraction evidence)

Each one that exists is a further backup root. Path safety is the project's: absolute, resolved (no symlink anywhere on
the path), no `..`, a real directory, neither inside nor around another root; otherwise `PROFILE_INCOMPLETE` with
`reason: extra_root_unsafe`. Inside a declared root only the files a ledger row names are included (original_blob for
`originals.storage_path`, receipt for an import's `source_receipt`, derived_resume for its other artifacts and units);
every other entry there is out of scope, counted in `out_of_scope_legacy` and recorded as such in the manifest. A row
naming a path under no root, or a file missing from a declared root, still refuses with `REFERENCED_OUTSIDE_SET`.
A row naming a credential-named path (the library's credential rule) refuses with `PROFILE_INCOMPLETE`,
`reason: credential_inclusion_forbidden` and a `referenced_credential` count, before any declared root is walked or
any referenced file is opened or hashed.
Adding a location is a reviewed change to `EXTRA_ROOTS`, never a run-time choice. Live, 2026-11-13: 4 roots,
100 included files (437,725 bytes), 6 unreferenced files counted as legacy.

### Required roles absent at their source (Q2a)

The base roles (canonical_ledger, intake_ledger, original_blob, receipt) are always required. `cursor` and
`review_bundle` are required only when their source exists. A role is absent only when its source does not exist at
all: no `mail_checkpoints` table in the ledger (cursor), neither `approvals/queue.jsonl` nor `public-packets.jsonl`
(review_bundle). `--check-profile` and the manifest list each by name with the reason `source_absent`
(`absent_roles`); it is never silent. A source that exists but is unreadable (a symlinked journal), or a table that
fails its schema pin, refuses as before. The manifest's `required_roles` is the full role set minus the absent ones.
`backup-verify` accepts a manifest only when `required_roles` contains every base role, `required_roles` and
`absent_roles` are disjoint and together are the full role set, every required role is present in the set, no member
carries an absent role, and an absent cursor means the ledger snapshot has no `mail_checkpoints` table. A set written
before this change (full `required_roles`, no `absent_roles`, no `root_owner`) still verifies. Live, 2026-11-13: both
cursor and review_bundle are `source_absent`.

### Owner and mode checks (Q3a)

Every included file and every directory from an included file up to, but not including, its root keeps the owner-only
rule: owned by the caller, directories 0700, files 0400 or 0600, one link. Excluded and out-of-scope entries are metadata
only (never opened); their owner and mode are not checked, but a symlink, special file or hard link among the walked
excluded entries is still refused and out-of-scope entries are never entered. A root (P or a declared root) may be
owned by another user and group-readable; it is refused with `root_group_or_other_writable` if group- or other-writable.
`--check-profile` prints `root_owner: caller|other` for P and the manifest records `root_owner` for every root. The
backup output set (directories 0700, members and manifest 0400) and restore are unchanged. Live, 2026-11-13: P is owned
by another user, mode 0750; the four declared roots are the caller's, 0700.

## Profile coverage (path relative to the project root)

| Path | Class |
| --- | --- |
| `processing-v1/ledger.sqlite` | canonical_ledger (+ cursor when `mail_checkpoints` exists) |
| `processing-v1/intake/intake.sqlite` | intake_ledger |
| `portal-queue-v1/portal.sqlite` | queue_store |
| `processing-v1/intake/blobs/<sha>`, `portal-queue-v1/objects/<sha>` | original_blob (name = content sha) |
| `processing-v1/intake/verification-receipts/<sha>`, `.../local-capture-receipts/<sha>`, `.../document-receipts/<sha>`, `processing-v1/mail/<sha>/receipt.json` | receipt |
| `processing-v1/intake/resolution-policies/<sha>` | resolution_policy |
| `approvals/{queue,decisions-applied,message-links,mail-drafts}.jsonl`, `public-packets.jsonl`, `ocr-review-v1/{reviews,corrections}.jsonl`, `analysis-packets-imported.jsonl` | review_bundle |
| `public-packets.json`, `site-changes/**`, `processing-v1/proposals/**`, `processing-v1/site-staging/**` | publication_store |
| `processing-v1/awaiting-ocr.jsonl`, `processing-v1/outbox/**` | queue_store |
| `processing-v1/mail/**`, `ocr/**` (page receipts, `current.json`, `indexes/`), `artifacts/evidence/*`, `context-v1/**`, `captured-inputs/<sha>.sqlite`, catalog cards of earlier engines `artifacts/<sha>-card.json` and `artifacts/catalog-card-artifacts/<sha>.json` | derived_resume |
| `processing-v1/.activation-intent-v1.json`, `.bound-trial-v1.json`, `portal-queue-v1/.canonical-binding-v1.json` | derived_resume (no writer in this package; kept by the include-unless-provably-not-needed rule) |
| `processing-v1/.adoption-disabled-v1.json`, `.adoption-config-live-v1.json` | configuration (mail adoption controls) |
| `processing-v1/backups/<run>/{ledger,intake}.sqlite[-wal,-shm,-journal]`, `manifest.json` | excluded: prior_backup (older per-run copies of the two included databases, written by `run_stages.backup_adoption_dbs`) |
| `processing-v1/extract/extract-<tmp>/**` | excluded: rebuildable (a fresh work dir per extract call; nothing opens it afterwards: enrollment already copied an accepted extraction's receipt and derivatives into `artifacts/evidence`, and a blocked one is redone by the next extract stage from the original blob and the OCR page receipts) |
| `processing-v1/runs/mail-seen-*.json` | derived_resume (the only record of which mail was marked read; its undo needs it) |
| `run-outputs/**`, `run-report.json`, everything else in `processing-v1/runs/**` | excluded: rebuildable |
| `*.lock`, `.page.lock`, `public-packets.KILL`, sandbox marker | excluded: process_state |
| `*.sqlite-wal`, `-shm`, `-journal` of a declared database | excluded: sqlite_sidecar |
| `.runtime`, `.env*`, keys, tokens | excluded: credential |

Any other file in scope, any symlink or special file leaves the profile incomplete. Directories are declared (empty ones
included) through `Profile.directories`; the library still refuses an undeclared directory. Out-of-scope entries are
declared through `Profile.outside`; nothing declared may sit under one.

Closure queries: ledger `originals.storage_path` and each extraction import's receipt (the path of its manifest's
`source_receipt` artifact, bound to `receipt_sha256`; in P that is `artifacts/evidence/<sha>`), the
intake `preservations`, portal `portal_versions`, and `original_resolutions` through the library's fixed reader. The
journals have no database row, so the profile binds each with a constant closure row holding its digest at profile
build time. Supported schemas are pinned from the reviewed migration modules (ledger, intake and portal), never taken
from the source database: a missing, changed or extra table, trigger or index is refused as `schema_drift`, and optional
migration groups are accepted only exactly or absent. The schema hash handed to the library is computed over the
reviewed reference rows built from those modules, not over the source database's `sqlite_master`. A corrupt or
unreadable database is refused with the fixed reason `database_unreadable`.

## Limits (library constants; no flag lifts one)

Sized in BACKUP-FIT-1 so the live project (2026-11-13: 3,275 in-scope files and 733 directories in P plus 100 files in
the declared roots, 430 MB included, largest member 46 MB) fits with at least 5x headroom on every axis. Re-sized
2026-12-09 (AGE-2373) from a read-only `--check-profile` of the live project: 21,456 stored entries (21,342 files, of
which 12,737 are extraction evidence; 122 out-of-scope entries), 2,314 directories, 1.32 GB included; the 2026-12-01
set's manifest was 1.27 MB for 2,332 files (about 490 bytes per entry, so about 10.5 MB now and 59 MB at the new entry
bound). The library's reference closure (originals, receipts, journals, resolutions) stays well under its bound.
Size and time re-sized 2026-12-21 (AGE-893) from the same check: 48,897 files, of which about 33,600 (7.0 GB) are
included, 82% of the old size bound. Copying writes and fsyncs each file; at the 10 to 15 ms per file measured on the
serving host that is 350 to 500 s, too close to the old 600 s. An attended window now needs about 10 minutes.

| Bound | Value | Refusal |
| --- | --- | --- |
| stored entries (files plus excluded files plus out-of-scope entries) | 120,000 (was 20,000) | `LIMIT_ENTRIES` |
| directory entries scanned | 480,000 (was 80,000; 4x the entry bound) | `LIMIT_ENTRIES` (`scope_entry_bound` in the library) |
| total included bytes | 32 GiB (was 8 GiB) | `LIMIT_BYTES` (`total_size_bound`) |
| one member | 256 MiB (unchanged; the live maximum is under half of it) | `LIMIT_BYTES` (`file_size_bound`) |
| manifest | 64 MiB (was 16 MiB) | `manifest_size_bound` |
| operation budget | 1,800 s (was 600 s) | `operation_timeout` |
| references per database | 10,000 (unchanged) | `reference_count_bound` |

A live project over a limit is refused; measure it with `--check-profile` first. A missing base role is incomplete
(`reason: required_role_missing`, listed in `missing_roles`); a missing cursor or review_bundle source is
`absent_roles` (see above).

## Attended backup: stop, audit, backup, restart (operator, weekly and before any engine re-pin)

`run-records.lock` is never quiescence: it covers only the run wrapper, while the arrival path, the daily mail, the console
and any `docker exec` session also write. `records quiescence-audit` checks all of them at one moment and writes the
`records-quiescence-v1` evidence `records backup` requires. It never calls `systemctl`; the operator captures unit states.
The evidence is an attestation the operator makes. The library does not authenticate it.

1. Stop every writer unit: `records-run.{service,timer}`, `records-arrival.{path,service}`,
   `deflockslo-daily-mail.{service,timer}`, `records-console.service`, `records-analysis.{service,timer}` and, where it is
   installed, `records-letter-send.{service,timer}`. End any ad-hoc
   `docker exec` session.
2. Capture states (the same unit list as `quiescence_audit.WRITER_UNITS`) with a capture-time first line:
   `{ echo "Captured=$(date +%s)"; echo; systemctl --user show -p Id,ActiveState,SubState <units>; } > units.txt`.
   A capture without `Captured=` or older than 120 s is `UNITS_STALE`. A pipe has no file age, so the time travels in the data.
3. Audit inside the records container (as the same user as the backup, or as root with `--roots-user`, see below):
   `docker exec -i CONTAINER records quiescence-audit --project P --runtime R --units-file - --out E < units.txt`.
   Exit 0 prints `evidence_sha256=<hex>`; exit 1 prints the failing codes (`WRITER_ACTIVE`, `UNITS_INCOMPLETE`,
   `UNITS_STALE`, `OPEN_FILE`, `PROC_UNREADABLE`, `RUN_LOCK_HELD`, `ARRIVAL_PENDING`, `ROOTS_UNSAFE`) and E records
   `false`. E's `roots` names P and every declared root that exists, and the open-file check covers each of them; run
   the audit as the same user as the backup (the declared roots are read from that user's home). Running as a
   non-root user inside the container reports `PROC_UNREADABLE` for the root processes it cannot inspect.
   As root, add `--roots-user NAME`: the roots are NAME's backup roots (project plus NAME's declared roots, from the
   password database, never HOME), every readable process's cwd and open files are scanned whatever its owner, and any
   process still unreadable keeps `PROC_UNREADABLE`. Only root may use it (`ROOTS_USER_REQUIRES_ROOT`, exit 2; unknown
   NAME is `ROOTS_USER_UNKNOWN`, exit 2). E then carries `roots_user`, and only the backup run by that same user
   accepts it. **Required ownership handoff:** the audit does not change E's owner. A newly created E is root-owned
   mode 0600 and NAME cannot read it until root transfers ownership. Choose a fresh, non-symlink E in NAME's private
   0700 handoff directory outside P, with every parent traversable by NAME. After a successful audit, in the same
   container/filesystem namespace as E, run as root `chown --no-dereference NAME E` (owner only, not `NAME:GROUP`).
   Verify E is a regular file owned by NAME, still mode 0600, and that its SHA-256 matches the digest printed by the
   audit. Do not make E group/world-readable, replace it through a symlink, or run backup as root to work around
   `EACCES`: root does not match `roots_user=NAME`. Keep the printed digest for step 4; ownership transfer does not
   change evidence bytes or extend the 120-second freshness window. If the window expires, repeat the audit using
   another fresh E and transfer it again. In this mode `open_files.count` and `proc_unreadable` count distinct processes, not targets; no pid or
   path is printed. Run lock and arrival are the live ones of `--runtime-socket` (one-shot helper and consumer need the
   same effective uid); no recorded state is accepted. Never skip unreadable processes or loosen permissions to pass. `ROOTS_UNSAFE` means
   a declared root failed the path-safety check. For `ARRIVAL_PENDING` drain it with one records run, then repeat from
   step 1. E must be outside P.
4. Within 120 s: `records backup --project P --into DIR --quiescence E --quiescence-sha256 <hex>`.
5. Restart the units and keep `DIR/backup-digests.jsonl` apart from the sets.

### Writer lease and end-of-window wake (opt-in; WP-19-1 slice 4)

`records writer-lease` adds one admission lease so a backup window does not depend on every writer being stopped by hand.
It is off unless `RECORDS_WRITER_LEASE` names an existing regular file (absolute path; never created). With it set, every
`records <command>` takes the lease **shared inside its own process** before it runs, so a writer started by
`docker exec -d` holds it until its own exit; a lease taken only by the launcher would not cover that child.
`records arrival mark-pending` alone is exempt: it must queue an arrival that comes in during a window (every other
`arrival` subcommand takes the lease). A writer that
finds the window open exits 75 (`WRITER_LEASE_HELD`); a missing, relative, symlinked or non-regular lease exits 2
(`WRITER_LEASE_INVALID`). The path must name the same file on both sides of a bind mount.

- `records writer-lease window --lease L --runtime R -- records backup ...` takes the lease exclusive without waiting
  (exit 75 if any writer holds it), runs the command with the lease inherited and `RECORDS_WRITER_LEASE` removed, and
  passes its exit code through. SIGTERM/SIGINT/SIGHUP are forwarded to the command. If the holder is killed, the window
  lasts until the command exits.
- At the end it writes **one** arrival wake, and only when arrival work is pending: systemd does not re-trigger an
  arrival that was held during the window. The wake creates and removes a dot-file in `R/arrival`, which stamp scans
  ignore. `records writer-lease wake --runtime R` does the same after a fence restores triggers. Without pending work
  nothing is written. A failed wake never replaces the command's exit code: the summary carries
  `wake_error: WRITER_LEASE_WAKE_FAILED` and the arrival stays pending for the next run (`wake` alone exits 1).
- `records writer-lease check --lease L` exits 0 when a writer would be admitted now, 75 when a window holds the lease.

The lease is not quiescence evidence. Writers outside the `records` entry point (the daily mail, other units) still need
the stop/audit steps above.
