# The daily records backup

`records backup-daily` copies a whole records project beside its working writers and proves the copy. It stops nothing,
waits for no lock and only reads the project. Not scheduled yet: until the unit calls it, the attended way in
[RECORDS-BACKUP-OPERATIONS.md](RECORDS-BACKUP-OPERATIONS.md) stays in force.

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
- `DIR-alerts/outside.txt`: the legacy folders that are left out on purpose, one name per line. Only folders: a file is copied
  even when its name stands there. Without this file nothing is left out as legacy.
- Nothing deletes a set or an object. BYTES is the space that must stay free: twice the `MIN_FREE_BYTES` of the engine.

## What is not in a set

Credential names; `*.sqlite-shm`; `*.lock`; a database log (`-wal`, `-journal`) that is replayed into its database; the run copies `processing-v1/backups/<run>/{ledger,intake}.sqlite`; what a run builds
again (`run-outputs/`, `run-report.json`, `processing-v1/runs/` without its `mail-seen-*.json`, `processing-v1/extract/extract-*/`);
the folders of `outside.txt`. Everything else is copied, also a kind of file nobody knows yet (`new_kinds` counts those). Files
outside the project come in when a database row names them with their hash, or with `--also` (a plain file, no database).
Empty folders are not kept.

## Codes

| Code | Meaning, and what to do |
| --- | --- |
| `BACKUP_OK` | whole and checked |
| `BACKUP_GAPS` | the set exists, something is missing or damaged in the project. The paths are under `gaps` in the list |
| `BACKUP_IMPORTED` | an old set, brought over whole by `tools/import_backup_v2.py`. If it had gaps, the answer is `BACKUP_GAPS` |
| `BACKUP_FAILED:already_running` | another run holds the log. No row |
| `BACKUP_FAILED:disk_low` | too little space above BYTES. Nothing new is stored, older sets are whole |
| `BACKUP_FAILED:project_never_quiet` | no moment without a change in 30 minutes. The next run tries again |
| `...:object_damaged:<12 characters>` | that object rotted. Move it out of `DIR/objects`; the next run stores it again from the project |
| `...:also_database` | `--also` names a `*.sqlite`. Its log would stay behind; only plain files can come in this way |
| `...:folders_overlap`, `...:path_unsafe` | DIR or NEW lies in the project (or the other way round), or a path is not absolute and plain |

Gap codes: `missing`, `unreadable`, `changed` (the hash is not the one a name or a row gives), `not_a_file` (a link or special
file), `path_unsafe`, `credential_named`, `hash_unknown` (a row names a file without its hash), `table_missing`, `database_damaged`.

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
   `manifest_sha256` with what the Health page or the journal showed that day.

   ```sh
   grep BACKUP_OK "$LOG"
   ```

3. Name it and restore it. Everything is checked before the first file is written. Expect `RESTORE_OK`. With any other code do
   not use `NEW`; take another name for the next try. You get `$NEW/project` and, for files from other places, `$NEW/outside`.

   ```sh
   SET=set-YYYYMMDDTHHMMSSffffffZ.json
   python3 -B -m campaign_tool.records backup-restore --into "$BACKUP" --set "$SET" --digests "$LOG" --to "$NEW" --floor "$FLOOR"
   ```

4. **Real recovery only. For a drill stop here** and use the container line below with `$NEW/project` as HOST_PROJECT. Stop the
   writer units first. The damaged project is renamed, never deleted. Then move what you miss from `$NEW/outside` to its place.

   ```sh
   mv "$PROJECT" "$PROJECT-damaged"
   mv "$NEW/project" "$PROJECT"
   ```

5. Ask the engine. This only reads. Expect the `already_adopted` count of the last run before the backup, and 0
   `new_messages` and 0 `incomplete_messages`. Then start the units.

   ```sh
   python3 -B -m campaign_tool.records adopt-mail --root "$PROJECT/processing-v1" --mail-history "$PROJECT/mail-history"
   ```

## In a container of the engine image

`HOST_` is a path on the machine, `C_` the path the live container uses (rows name files by it). Both backup folders exist, have
mode 0700 and belong to CONTAINER_USER. Repeat the ROOT line for every declared store outside the project. HOST_CHECKOUT is a
checkout of merged main.

```
docker run --rm --init --network none --read-only --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges \
  --user CONTAINER_USER --workdir /engine --entrypoint CONTAINER_PYTHON \
  --mount type=bind,src=HOST_CHECKOUT,dst=/engine,readonly \
  --mount type=bind,src=HOST_PROJECT,dst=C_PROJECT,readonly \
  --mount type=bind,src=HOST_ROOT,dst=C_ROOT,readonly \
  --mount type=bind,src=HOST_REVIEWS_FILE,dst=HOST_REVIEWS_FILE,readonly \
  --mount type=bind,src=HOST_DECISIONS_FILE,dst=HOST_DECISIONS_FILE,readonly \
  --mount type=bind,src=HOST_BACKUP_DIR,dst=C_BACKUP_DIR \
  --mount type=bind,src=HOST_BACKUP_DIR-alerts,dst=C_BACKUP_DIR-alerts \
  EXPECTED_IMAGE -B -m campaign_tool.records backup-daily --project C_PROJECT --into C_BACKUP_DIR \
  --also HOST_REVIEWS_FILE --also HOST_DECISIONS_FILE --floor TWICE_MIN_FREE
```

- **Import an old set, the newest one before the first daily set:** leave out the project, ROOT and `--also` mounts and end the line
  in `EXPECTED_IMAGE -B tools/import_backup_v2.py --into C_BACKUP_DIR --set C_BACKUP_DIR/set-<utc> --floor TWICE_MIN_FREE`. The
  first import writes `outside.txt`; without it the first daily set copies the whole legacy tree. Read it before you go on.
  C_BACKUP_DIR must be the path the old rows name, else the answer is `digest_not_trusted`.
- **Restore:** leave out the same mounts, mount the folder that will hold NEW as `dst=/restore`, and use `--to /restore/NEW`.
- **Drill:** the line with `HOST_NEW/project` as HOST_PROJECT and the command of step 5 with C_PROJECT.
