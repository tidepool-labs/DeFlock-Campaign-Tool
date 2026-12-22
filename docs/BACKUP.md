# Backup, verify and restore

One verified tar per campaign that an organizer can keep outside any provider and restore
into an empty directory. Code: `campaign_tool/backup.py`, `workers/workspace/src/export.ts`,
the `backup` job kind, and the Settings > Backup button.

## Archive format

An uncompressed PAX tar (originals are usually already compressed; the archive is meant to
be encrypted by the organizer before it is stored anywhere shared). The first member is
`manifest.json`:

```json
{"schema_version": 1, "engine_version": "0.1.0.dev0", "created_at": "...",
 "source": {"kind": "local", "root_name": "campaign"} | {"kind": "hosted", "campaign_id": "...", "exported_at": "..."},
 "files": {"campaign.json": {"sha256": "...", "bytes": 123}, "...": {}},
 "counts": {"objects": 1, "receipts": 1, "files": 5, "bytes": 4096}}
```

Members, in order, for a local campaign: `campaign.json`, `content/**`, `kit/**`,
`private/ledger.sqlite` (a consistent copy taken with the SQLite backup API),
`private/objects/<sha256>`. Every member has mode `0600`, uid/gid 0 and no owner names.
Symlinks, `public/` (rebuildable), `.env` and anything else are never archived. Export refuses
to overwrite an existing path and refuses a stored object whose bytes do not match its
hash-named file (`intake integrity problem`), leaving nothing behind on failure.

### Member namespace

A manifest may list only these `files` names, matched as exact strings (no normalization, no
prefix-only matching): `campaign.json`; any nonempty path below `content/` or `kit/` (organizer-authored,
any safe nested name); `private/ledger.sqlite`; `private/d1-export.json`; and
`private/objects/<64 lowercase hex>`; and, only in an archive made with `--private-work` (see
[private finding work](#private-finding-work---private-work)), `private/drafts/<id>.json`,
`private/reviews/<id>.json`, `private/reviews/binding-log.jsonl`, `private/review-assignments/<id>.json`
(`<id>` is 1-64 of `A-Z a-z 0-9 _ -`), `private/reviewers.json`, `private/reply-asks.json` and `private/campaign-id.json`. `manifest.json` is the archive envelope and is never listed. Every
other name, including a bare `content`, `kit`, `private` or `private/objects` file, a root file such as
`untracked.txt`, an unknown `private/` file, or components after a listed member, is refused with
`invalid_manifest: unsupported_member_path` by `verify`, `restore`, `backup-diff`, `backup-list` and
`backup-drill` before anything is extracted or any restore target is touched. Such names cannot be
restored or re-exported, so they are refused rather than silently dropped. Older self-consistent
archives that carry out-of-profile members are therefore now refused; there is no override and no
partial restore. This is a path profile, not an authenticity check: pass `--expect-manifest-sha256`
to detect a rewritten manifest.

A plain archive (local or hosted) is built in a private sibling staging directory
(`.deflock-archive-*`, mode 0700, payload `archive.partial`, mode 0600) in the same folder as the
requested file, never under the requested name. Only after the complete archive passes the manifest,
byte-hash and metadata-closure verification is it published under its final name with a same-filesystem
hard link, which never replaces anything: if a file or link appears at that name first, export stops with
`archive appeared before publication; choose a new file name` and the other file is untouched. A
filesystem without hard links stops the export (no copy fallback). Ordinary failure, Ctrl-C and `SystemExit` remove the
staging directory and leave nothing under the final name. A process killed abruptly (for example SIGKILL
or a crash) before publication may leave its private `.deflock-archive-*` directory behind but never a
partial archive under the requested name; it is not an archive and not a retention candidate, and nothing
removes it automatically. After publication the final file is complete. This is process-crash safety, not a
promise about power loss or a stronger snapshot of changing source files. Encrypted exports keep their own
publication path.

The ledger snapshot is taken before file enumeration. Every object referenced by
that snapshot must have an archived original with the same SHA-256 and byte count;
every receipt must reference an object in the snapshot. Missing originals, dangling
references and unreadable or unsupported ledgers stop export. Both SQLite connections
close before the standalone snapshot is hashed. Export verifies the completed archive
before returning success, catching file changes between hashing and archive writing.

For a hosted campaign the members are `campaign.json` (derived from the campaign row),
`private/d1-export.json` (canonical JSON of `GET /api/runner/export.json`) and
`private/objects/<sha256>` for every `original` row, each fetched by hash and verified
before it is stored.
The D1 table inventory, original byte counts and original references are validated.
Re-exporting a restored hosted archive preserves its D1 metadata. A directory with
both a local ledger and a D1 export is refused as ambiguous.

## Commands

```
python3 -m campaign_tool backup  --directory D --out backup.tar
python3 -m campaign_tool verify  --file backup.tar
python3 -m campaign_tool restore --file backup.tar --directory NEW_EMPTY_DIR
```

`backup` prints `manifest_sha256`, the digest of the manifest as written. Record it
somewhere the archive is not (the campaign's private notes, a password manager). Pass it
back with `verify --expect-manifest-sha256 <digest>`: the manifest travels inside the
archive, so without it `verify` is an integrity and consistency check (corruption, a
truncated copy, a member swapped without updating the manifest), not tamper detection —
whoever can rewrite a member can rewrite `manifest.json` in the same archive.

`verify` re-hashes every member against the manifest and reports `ok`, `files`, `verified`,
`manifest_sha256` and `problems` with stable codes: `manifest_digest_mismatch` (when an
expected digest was given), `hash_mismatch`, `size_mismatch` (reported once, not also
as missing), `missing_member`, `not_in_manifest`, `unsafe_member_name` (absolute paths,
`..`, drive letters, NUL), `unsafe_member_type` (links, devices, FIFOs), and
`manifest.json missing`. Any problem raises `BackupError`; the CLI exits 1 with
`Stopped: ...` and no traceback.

Verification also reads the archived ledger or D1 export and checks its required
originals against the manifest, including their hashes, lengths, references and
counts. An older incomplete archive is rejected even when every listed member
matches its checksum. Duplicate JSON keys or tar members, malformed entries and
conflicting paths are refused. Member count and size limits apply during verification.

`restore` refuses a non-empty or symlinked target, verifies first, extracts member by member
with `O_EXCL`, directories `0700` and files `0600`, re-hashes every file on disk, and on
failure removes only what it created. It rechecks byte counts and metadata-to-original
closure on the restored files. The restored ledger is a working database
(`campaign_tool status` reads it).

Restore also guards the target while it works. The target is captured before verification
(absent, or a real empty directory with its inode and mode) and checked again once
verification has finished, before anything is created or changed; if it appeared, vanished,
was replaced by another directory or a link, or gained an entry meanwhile, restore stops with
`restore target changed during verification; nothing restored` and does not touch it. A new
root is created with an exclusive `mkdir`, so a directory that won the race is never adopted.
Every file and directory restore creates is recorded by inode at creation. A later failure
removes those entries in reverse order, and only while each is still the same inode; entries
that arrived or were replaced since, and any directory that still holds them, are kept. An
empty directory that existed before the restore is never removed and gets its original mode
back; a root restore created is removed only when it is empty. If an entry restore did not
create is found in the tree before it would report success (or in the way of an extraction),
it stops with `restore target changed during restore; refusing unowned entries` rather than
return a mixed-owner campaign, and leaves that entry in place (with the directories leading
to it). Restore takes no lock and is not a defence against a hostile process that rewrites
files it already wrote; it protects data that is not its own.

Python API: `backup.export(root, out_path) -> manifest` (with `manifest_sha256`),
`backup.verify(path, expected_manifest_sha256=None) -> report`,
`backup.restore(path, root) -> report`, `backup.export_hosted(client, out_path) -> manifest`
where `client.get(path) -> bytes` is bound to the runner token.

`python3 -m campaign_tool backup-diff --file backup.tar --directory D [--expect-manifest-sha256 <digest>] [--gnupg-home DIR]`
answers "is my backup current?". It re-verifies the archive first (a damaged or rewritten
archive stops with `Stopped: ...`, exit 1, and no diff), then compares the manifest with the
files a new `backup` of D would include and prints JSON: `current`, sorted `added`, `removed`
and `changed` names (each capped at 200, the rest counted under `more`) and `unchanged`.
Names only, no hashes or content. Exit 0 when current, 3 on drift. The ledger is hashed from
a temporary snapshot, as in `backup`; nothing is written in D or the archive. An encrypted
archive (see Encrypted archives) is read too; its report adds `encrypted: true`.
Python API: `backup.diff(archive, root, expected_manifest_sha256=None, gnupg_home=None) -> report`.

## Hosted campaigns

- `GET /api/export.json` (Access-protected) streams the campaign's exportable tables
  as one JSON document (`schema_version`, `campaign_id`, `exported_at`, `tables`,
  `rows`). Fetch originals separately by hash. The subscriber table stays private.
  Subscriber webhook rows retain their replay key, time and recognized event kind.
  The exporter omits legacy address and provider-event hashes from the payload,
  using an empty object for unknown or unreadable payloads. This leaves stored
  audit rows and earlier backups unchanged. Other event types keep their payloads.
- `GET /api/runner/export.json` is the same document for the runner (bearer token), which
  makes the runner token a whole-database credential (see WORKERS.md).
- `POST /api/backup` (Settings > Queue backup job) enqueues one `backup` job per organizer
  per day (idempotency key `backup:<day>:<email>`). The runner (not yet built, see
  [ROADMAP.md](ROADMAP.md)) is expected to execute `export_hosted(client, out)` and store the
  archive where the organizer configured, with the manifest counts and archive hash in the
  job outputs. Until then the job sits queued. For a manual export, G runs the following
  **on the runner host**, using its existing `WORKSPACE_URL` and `RUNNER_TOKEN` environment:

  ```sh
  python3 -m runner export-hosted --out /private-backups/hosted.tar
  ```

  No token argument is accepted, and the token and remote error bodies are never printed.
  The command writes a new private (0600) archive, verifies it, then prints JSON with
  `manifest_sha256` and `objects`. Record that digest separately and verify after copying:
  `python3 -m campaign_tool verify --file /private-backups/hosted.tar --expect-manifest-sha256 <digest>`.
  Existing output files are never overwritten. Fetch/hash/size failures stop with exit 1
  and remove the incomplete new archive; missing environment/invalid arguments exit 2.
  This command only reads the hosted API and writes locally: it does not enqueue jobs,
  send mail, publish, encrypt, or upload the backup. Raw `mail/` originals are included
  through their original rows, fetched by hash just like other originals.

## Flock store

`tools/flock_backup.py` archives the private flock store (outside the repo): the regular files
under `agencies/` and `regions/`, and `LAW.csv`. Symlinks are never followed; they, dot-files
(`.monitor.lock`, `.*.tmp`) and any other root entry are skipped and counted in the manifest
(`skipped_links`, `skipped_hidden`, `skipped_other`). Same tar rules as above (PAX, `manifest.json`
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
printed `manifest_sha256` elsewhere. `verify` and `restore` name each bad member (codes as above, plus
`duplicate_member`) and exit 1; `restore` verifies first, never overwrites, extracts 0700/0600 and
re-hashes on disk. Their output is counts only; file names appear only in errors. `diff` verifies the archive
first (a bad one stops, exit 1, no diff), then prints JSON naming store files `added`, `removed` or
`changed` (sha256 or size) since it, each capped at 200 (rest under `more`), plus `unchanged` and
`store_skipped`; names only, nothing written. Exit 0 when `current`, 3 on drift (a new backup is due).
`restore --agency SLUG` still verifies the whole archive first (a bad member anywhere refuses it), then extracts and
re-hashes only `agencies/SLUG/` and prints `restored agency=SLUG files=N bytes=M`; an agency not in the archive exits 1
and creates nothing. It never writes into a live store: copy the restored folder back by hand.

## Limits and cautions

Member limit 2 GiB and 200,000 members. The archive contains private records, the receipt
ledger and the D1 export, so treat it as the most sensitive file the campaign produces:
encrypt it (`age` or GPG), store it off the provider, verify after copying, and test a
restore into a scratch directory before relying on it. Backups are not a publication path
and never reach the public bucket.

These checks cover the archive's documented originals and metadata. They do not
provide a transaction spanning mutable `content/` and `kit/` files, an inventory
of the full records runtime, or recovery of hosted derived R2 text. The records
recovery-v2 library has a separate declared-profile and caller-quiescence contract.

## Private finding work (`--private-work`)

`python3 -m campaign_tool backup --directory D --out F --encrypt-to organizer.asc --private-work` also
archives the finding drafts (`private/drafts/`), review receipts and their binding log
(`private/reviews/`), review assignments (`private/review-assignments/`), the reviewer roster
(`private/reviewers.json`), the record of the day each agency was asked (`private/reply-asks.json`) and the
campaign's receipt-binding id (`private/campaign-id.json`, without which the restored receipts would not count
for this campaign once a new review there wrote a fresh id), by the
exact names listed in the [member namespace](#member-namespace), each
hashed in the manifest. They hold reviewer names and declared interests, so the flag is refused unless the
archive is encrypted (`--encrypt-to`, or `backup.encrypt_to` in `campaign.json` with `--into`). Only files
directly in those folders are taken: a symlink, a special file, a subfolder or any other name there refuses
the whole backup and nothing is written; the refusal names the folder, never the unexpected name. The roster,
the asking record and the id file must each be a regular file: a link, folder or special file in their place
refuses the backup too. A restored asking record keeps an early `finding publish` waiting, as on the source, and
the restored id keeps the carried receipts counting, also after a new review on the restored copy. `verify`,
`restore` (0600 files in 0700 folders, empty target only), `backup-diff`, `backup-list` and `backup-drill`
accept these members; `backup-diff` compares them only against an archive that holds them. Without the flag
the archive is unchanged. The campaign register, `public/` and every other `private/` file (for example
withdrawn findings and the publication log) stay outside every archive.

## Restore drill

`python3 -m campaign_tool backup-drill --file ARCHIVE [--expect-manifest-sha256 D] [--receipt OUT.json] [--gnupg-home DIR]`
proves an archive restores into a working campaign without touching the source: it verifies the
archive, restores it into a fresh `deflock-drill-*/campaign` temp directory, runs the store check
(`status --check`) and `doctor` on that copy, then removes the copy. It prints one receipt JSON
(archive basename, manifest digest, per-step result; no paths or file digests); `--receipt` also
writes it with mode 0600 and never overwrites. Exit 0 pass, 3 fail, 1 when the archive is missing.
An encrypted ARCHIVE is decrypted once, with your GnuPG key or the one in `--gnupg-home DIR`, into a
private temp copy that every step uses and that is removed afterwards; the receipt says
`"encrypted": true`. A key that cannot decrypt it is a failed `verify` step ("cannot decrypt"), exit 3.

## Archive inventory and keep rule

`python3 -m campaign_tool backup-list --dir DIR [--keep-daily N] [--keep-weekly M] [--gnupg-home DIR]`
re-verifies every `*.tar` and `*.tar.gpg` directly in `DIR` (symlinks are listed under `skipped` and never opened; other files and
subfolders are ignored) and prints each archive's `encrypted` flag (read from its content, not its name), `created_at`, size, manifest digest and verify
result, newest first, failed ones last. With a keep rule it also names, among verified archives,
the newest per UTC day for the `N` most recent days and the newest per ISO week for the `M` most
recent weeks (`keep`), the rest (`would_not_keep`) and the failed ones (`failed_never_kept`). It is a
report only: nothing is deleted, renamed or written. Exit 0, 3 when any archive failed, 1 for a bad folder.

## Encrypted archives

`python3 -m campaign_tool backup --directory D --out F --encrypt-to organizer.asc` writes `F` as an
OpenPGP message encrypted to the public key in `organizer.asc` (GnuPG, the `gpg` binary). The plain
tar is written and verified only inside a private temp folder; nothing unencrypted is left beside
`F`, and a failed run leaves no `F` unless the encrypted file was already linked as `F` (then `F` is
complete and must be verified, not removed blindly). Encryption uses a fresh empty GnuPG home, so your keyring is
never read or changed and the private key does not need to be on the backup machine. Make a key
once on the organizer's own computer and export only the public half:

    gpg --quick-gen-key "Campaign Backups <you@example.org>" default default never
    gpg --armor --export "Campaign Backups" > organizer.asc

`verify --file F` and `restore --file F --directory NEW` recognise an encrypted archive and decrypt
it into a private temp copy (removed afterwards) with your normal GnuPG key, or the one in
`--gnupg-home DIR`. `--expect-manifest-sha256` works as for plain archives. Plain `.tar` archives
read exactly as before. `backup` names the key's fingerprint instead of the unencrypted warning.
Decryption needs the private key and its passphrase: keep them apart from the archives. Losing the
private key loses every backup encrypted to it. `backup-drill` and `backup-list` read encrypted archives
(see above).

The encrypted file is staged in a hidden `.F.<random>.partial` (mode 0600) beside `F`, created
exclusively and tracked by the inode this run created. If that name already exists the run stops
and leaves the existing entry untouched. If the partial is removed or replaced (by a file, link or
folder) before the recipient check or before `F` is linked, the run stops with `encrypted archive
staging changed; nothing published`, publishes nothing, and deletes only a partial that is still
the same file it created; a replacement is left in place for you to inspect. `F` itself is still
linked without replacing anything. This is a check at each step, not an atomic guarantee: the
output folder must be trusted and not changed by other processes while a backup runs. An abrupt
stop (kill, crash, power loss) can leave the hidden 0600 partial, which is not a finished archive;
after `F` is linked it can also sit beside a complete `F`. Nothing removes old partials
automatically, so delete them by hand once no backup is running.

`backup-diff --file F.tar.gpg --directory D [--gnupg-home DIR] [--expect-manifest-sha256 <digest>]`
detects an encrypted archive by content, decrypts it once with your normal GnuPG key (or the one in
`--gnupg-home DIR`) into the same private temp copy the other readers use, runs the whole comparison
against that single copy, and removes it afterwards, also on failure. It prints the same added,
removed and changed lists as for a plain archive plus `encrypted: true`; plain reports have no such
key. A key that cannot decrypt, a missing `gpg`, or decrypted bytes that are not a valid archive stop
with `Stopped: ...`, exit 1, empty output and nothing left behind. `--expect-manifest-sha256` works as
for plain archives. The check proves the archive is intact and matches the recorded digest, not who
made it: encryption does not authenticate origin, so keep the digest from `backup` out of band.

## Scheduled backups

`backup --directory D --into DIR [--encrypt-to KEY]` writes a new `DIR/deflock-backup-<UTC YYYYmmddTHHMMSSZ>.tar`
(`.tar.gpg` when encrypting) and prints one line, `backup ok: NAME encrypted|UNENCRYPTED files=N bytes=B manifest_sha256=HEX`;
a failure prints one `backup failed: ...` line on stderr and exits 1, leaving no partial archive. `DIR` must exist, be a
real folder (not a link) and not be group- or other-writable. It never overwrites; `DIR/.deflock-backup.lock` stops
overlapping runs. After an abrupt stop (killed process, crash, power loss) the lock stays and is never removed
automatically: first make sure no backup is running, then remove the lock and any leftover `.deflock-archive-*` directory by hand;
neither is a finished archive. The key is `--encrypt-to`, else `"backup": {"encrypt_to":
"organizer.asc"}` in `campaign.json` (relative to the campaign folder); with neither the line says `UNENCRYPTED`.

User timer, two files in `~/.config/systemd/user/`
(then `systemctl --user enable --now deflock-backup.timer`):

    # deflock-backup.service
    [Service]
    Type=oneshot
    ExecStart=/usr/bin/python3 -m campaign_tool backup --directory %h/campaign --into %h/backups
    WorkingDirectory=%h/DeFlock-Campaign-Tool

    # deflock-backup.timer
    [Timer]
    OnCalendar=daily
    Persistent=true
    [Install]
    WantedBy=timers.target

Or one crontab line: `17 2 * * * cd ~/DeFlock-Campaign-Tool && python3 -m campaign_tool backup --directory ~/campaign --into ~/backups`

Keep rule: `python3 -m campaign_tool backup-list --dir ~/backups --keep-daily 7 --keep-weekly 8` shows what it would
retain. It covers `*.tar` and `*.tar.gpg` (encrypted archives need your GnuPG key or `--gnupg-home DIR`). This installs nothing; deleting stays manual.

## Not done

Restore of a hosted
campaign back into D1 and R2 (the export is readable JSON and hash-named objects, so a restore
script is straightforward but not written), and retention deletion (`backup-list` only reports).

## Backup reminders in today

`python3 -m campaign_tool today --directory ~/campaign --backups ~/backups [--backup-days N]` adds at most one `backup_due`
item when `~/backups` holds no archive that `backup-list` reports as verified, or the newest verified one is too old.
`--backup-days` is 1 to 90 (default 7) and needs `--backups`. Without `--backups` nothing is read and the output is unchanged.

- **Age** comes from the archive's recorded `created_at` (never the file name or modification time), converted to UTC,
  counted in UTC calendar days up to `--as-of` (default today). Due means strictly more than N days: exactly N is not due.
  `--as-of` is a planning date: an archive dated after it is not overdue.
- **No backup versus failure.** An archive that cannot be verified (corrupt, unreadable, or encrypted without a usable key
  or GnuPG) never counts; each one is listed by name as an `unreadable` item with a `backup-list --dir ~/backups` command.
  A symlinked archive is named and never opened. An unreadable folder gives "Could not establish a verified backup".
  Encrypted archives count only if the normal local GnuPG setup can decrypt and verify them.
- **Manual only.** The reminder names `backup --directory ~/campaign --into ~/backups` (arguments shell-quoted, so paths
  with spaces work). Today never runs it, and creates, deletes or repairs nothing.
