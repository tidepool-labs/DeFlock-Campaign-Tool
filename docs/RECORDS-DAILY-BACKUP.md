# The daily records backup

`records backup-daily` copies a whole records project beside its working writers and proves the copy. It stops nothing,
waits for no lock and only reads the project. The unit `records-backup-check` runs it every day at 06:10, and the System health
page shows the last run and its age. A run that Docker did not start or that systemd ended leaves no row in the log. How the
unit's last run ended stands in `RUNTIME_DIR/backup/last-run`, and no row is called good unless that says `success`. A host gets that with the steps under "Backup check" in
[the runtime README](../deploy/records-runtime/README.md): import the newest old set, read `outside.txt`, take the first set by hand,
then the timer. The go-live proof still reads the attended sets of [RECORDS-BACKUP-OPERATIONS.md](RECORDS-BACKUP-OPERATIONS.md).

| Command | What it does |
| --- | --- |
| `backup-daily --project P --into DIR --floor BYTES [--also FILE]...` | takes one set, checks it, adds one row to the digest log |
| `backup-verify --into DIR --set NAME --digests LOG` | checks any set again: every object, every database, all they name |
| `backup-restore --into DIR --set NAME --digests LOG --to NEW --floor BYTES` | checks a set, then puts it into the new folder NEW and reads it again |

Exit 0 means the code ends in `_OK`. Only codes and counts are printed, never a name or a path.

## Where things are

- `DIR/objects/<sha256>`: the bytes, equal bytes once. `DIR/sets/set-<utc>.json`: the private list of one set, with the path,
  hash, size and mode of each file, `gaps`, and `skipped` (what was left out, by which rule, and how many files).
- `DIR-alerts/backup-digests.jsonl` (the LOG): one row per run. A set counts only with its row here.
- `RUNTIME_DIR/backup/` on the host belongs to the user of the unit, and System health reads it. `backup-digests.jsonl` has the row of
  each run of the unit once more, out of reach for the user in the container. `last-run` says how the last one ended: `began` while it
  runs, then systemd's word (`success`, `exit-code`, `timeout`, `signal`). An import or a run by hand changes neither.
- `DIR-alerts/outside.txt`: the legacy folders that are left out on purpose, one name per line. Only folders: a file is copied
  even when its name stands there. Without this file nothing is left out as legacy.
- Nothing deletes a set or an object. BYTES is the space that must stay free: twice the `MIN_FREE_BYTES` of the engine.

## What is not in a set

Credential names; `*.sqlite-shm`; `*.lock`; a database log (`-wal`, `-journal`) that is replayed into its database; the run copies `processing-v1/backups/<run>/{ledger,intake}.sqlite`; what a run builds
again (`run-outputs/`, `run-report.json`, `processing-v1/runs/` without its `mail-seen-*.json`, `processing-v1/extract/extract-*/`);
the folders of `outside.txt`; a link that leads to a place in the project (rule `link`; that place is judged under its own name).
Everything else is copied, also a kind of file nobody knows yet (`new_kinds` counts those). Files outside the project come in when
a database row names them with their hash, or with `--also` (a plain file, no database). When a later run does not see the folder
of such a row's file at all, that is no gap as long as a set has the bytes. Empty folders are not kept.

## Codes

| Code | Meaning, and what to do |
| --- | --- |
| `BACKUP_OK` | whole and checked |
| `BACKUP_GAPS` | the set exists, but a file is missing or damaged, in the project or in the set; a decision file that did not arrive whole counts too. The paths are under `gaps` in the list |
| `BACKUP_IMPORTED` | an old set, brought over whole by `tools/import_backup_v2.py`. If it had gaps, the answer is `BACKUP_GAPS` |
| `BACKUP_FAILED:already_running` | another run holds the log. No row in the LOG |
| `BACKUP_FAILED:disk_low` | too little space above BYTES. Nothing new is stored, older sets are whole |
| `BACKUP_FAILED:project_never_quiet` | no moment without a change in 30 minutes. The next run tries again |
| `...:object_damaged:<12 characters>` | that object rotted. Move it out of `DIR/objects`; the next run stores it again from the project |
| `...:also_database` | `--also` names a `*.sqlite`. Its log would stay behind; only plain files can come in this way |
| `...:folders_overlap`, `...:path_unsafe` | DIR or NEW lies in the project (or the other way round), or a path is not absolute and plain |

Gap codes: `missing`, `unreadable`, `changed` (the hash is not the one a name or a row gives), `not_a_file` (a special file, or
a link that leads out of the project, or an `--also` that is no plain file), `path_unsafe`, `credential_named`, `hash_unknown` (a row names a file without its hash),
`table_missing`, `database_damaged`.

## Restore, step by step

Run this from a checkout of the engine, as a user who can read the backup folder. Fill in the first five lines and copy the rest.

1. Fill in. `NEW` must not exist yet. `PROJECT` is the project's own path: the ledger holds absolute paths.

   ```sh
   BACKUP=/path/to/backup
   NEW=/path/to/new-folder
   PROJECT=/path/to/project
   FLOOR=2147483648
   LOG="$BACKUP-alerts/backup-digests.jsonl"
   ```

2. Show the good sets, newest last. Take the last one from before the damage and compare the first 12 characters of its
   `manifest_sha256` with what the Health page showed that day, or with the row in `RUNTIME_DIR/backup/`.

   ```sh
   grep BACKUP_OK "$LOG"
   ```

3. Name it and restore it. Everything is checked before the first file is written. Expect `RESTORE_OK`. With any other code do
   not use `NEW`; take another name for the next try. You get `$NEW/project` and, for files from other places, `$NEW/outside`.

   ```sh
   SET=set-YYYYMMDDTHHMMSSffffffZ.json
   python3 -B -m campaign_tool.records backup-restore --into "$BACKUP" --set "$SET" --digests "$LOG" --to "$NEW" --floor "$FLOOR"
   ```

4. **Real recovery only. For a drill stop here** and go on with "Drill" at the end of this page. In a real recovery stop the
   writer units first. The damaged project is renamed, never deleted. Then move what you miss from `$NEW/outside` to its place.

   ```sh
   mv "$PROJECT" "$PROJECT-damaged"
   mv "$NEW/project" "$PROJECT"
   ```

   Before the console's decision journal goes back: remove `DECISIONS_DIR/SEND-ON` and stop the console, and start it again only
   after the next export. The old journal does not know a letter that went out since. If the project goes back too, nothing here
   knows it: look into the Sent folder before SEND-ON returns.

5. Ask the engine. This only reads. Expect the `already_adopted` count of the last run before the backup, and 0
   `new_messages` and 0 `incomplete_messages`. Then run `records public-packets status` once with the project: a set has no lock
   files, and the packets page of the console says "unavailable" until this one is back. Then start the units.

   ```sh
   python3 -B -m campaign_tool.records adopt-mail --root "$PROJECT/processing-v1" --mail-history "$PROJECT/mail-history"
   ```

## In a container of the engine image

The daily set needs nothing from here: the rendered unit holds its whole line, and `systemctl --user start
records-backup-check.service` takes a set by hand. The line below is for the import, a restore and a drill. `HOST_` is a path on the
machine, `C_` the path the live container uses (rows name files by it). Both backup folders exist, have mode 0700 and belong to
CONTAINER_USER. HOST_CHECKOUT is a checkout of merged main that others can read (`umask 022` before it is made).

```
docker run --rm --init --network none --read-only --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges \
  --user CONTAINER_USER --workdir /engine --entrypoint CONTAINER_PYTHON \
  --mount type=bind,src=HOST_CHECKOUT,dst=/engine,readonly \
  --mount type=bind,src=HOST_BACKUP_DIR,dst=C_BACKUP_DIR \
  --mount type=bind,src=HOST_BACKUP_DIR-alerts,dst=C_BACKUP_DIR-alerts \
  EXPECTED_IMAGE -B COMMAND
```

- **Import an old set, the newest one before the first daily set:** COMMAND is
  `tools/import_backup_v2.py --into C_BACKUP_DIR --set C_BACKUP_DIR/set-<utc> --floor TWICE_MIN_FREE`. The
  first import writes `outside.txt`; without it the first daily set copies the whole legacy tree. Read it before you go on.
  C_BACKUP_DIR must be the path the old rows name, else the answer is `digest_not_trusted`.
- **Restore:** mount a folder that belongs to CONTAINER_USER as `dst=/restore` (`docker exec -u CONTAINER_USER CONTAINER mkdir -m 0700`
  makes one). COMMAND is the one of step 3 with `--to /restore/NEW`.
- **Drill:** add `--mount type=bind,src=HOST_NEW/project,dst=C_PROJECT,readonly`. COMMAND is the one of step 5 with C_PROJECT.
