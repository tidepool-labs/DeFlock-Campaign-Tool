# Mail-history adoption (`records adopt-mail`)

`campaign_tool/records/mail_adoption.py` takes the receipts of a saved mail export into the canonical records
ledger and tags each run `source=mail-history`. This command decides which receipts are saved. `original_store.py`
holds the one check of saved mail, and `Store`, the one step that saves mail and dropped documents. The command only
reads the export folder: it never connects to a mailbox, runs an exporter, sends mail, or deletes or moves a file.

## Run it

    python3 -m campaign_tool.records adopt-mail \
        --root <private processing root> \
        --mail-history <frozen export root containing receipts/> \
        [--config <owner-only adoption config>] [--apply [--run-id <name of the backup>]]

- Without `--apply` it is a dry run. With `--config` the dry run shows the gate decision an apply would get.
- `--apply` needs a config that opens the gate.
- The export root must not be inside the records root, and neither path may be a symlink.

The daily run starts the apply, once, in its `adoption` stage. The dry run is for a person at the command line.

## One apply

All of it happens under one hold of the records-root lock:

1. The config and the gate are read again.
2. Every receipt is looked at once: the rows of saved mail are compared and every stored original is hashed.
3. If anything will be written (a message to save or to resume, or a dead run to close), the ledger and the intake
   catalog are backed up into `<root>/backups/<name>/`, checked, and listed with their hashes in `manifest.json`.
   Nothing is written before this backup is whole. If it fails, the apply ends with `adoption_backup_failed` (exit 2).
4. Dead runs are closed, then the messages are saved, one by one.
5. The messages of this apply are looked at again. The others were looked at in step 2; what happens to them later,
   and mail that arrives meanwhile, is seen by the next run.

If a stopped writer left a WAL or a journal beside one of the two databases, the backup is taken before step 2, also
when nothing is new: settling it writes into the file. The backup reads a WAL without moving it, so after a failed
backup both files are byte for byte as they were. A rollback journal is the exception: SQLite has to undo the broken-off
transaction before anybody can read the file.

The daily run names the backup by its run id. An apply by hand names it `mail-history-<32 hex digits>`, which is also the
`run_id` of its report if it had messages to save; `--run-id` gives another name. The newest nine whose name begins with `mail-history-` and the newest nine others are
kept. A name given with `--run-id` counts among those of the daily runs, and a backup that has this name already is
replaced. A backup is made as `.half-<name>` and gets its name when it is whole; one that was cut off is removed by the
stage, or by the next backup. It holds the two databases only, not the stored files (docs/RECORDS_BACKUP_V2.md).

## The gate (configuration, never file deletion)

The config is an owner-only regular file, at most 64 KiB, no symlink, no repeated and no other keys:

    {"schema": "mail-history-adoption-v1",
     "source": "mail-history",
     "adoption": "enabled" | "disabled",
     "disable_marker_sha256": null | "<64 lowercase hex>"}

Schema `mail-history-adoption-v2` loads as well. Its two extra fields, `legacy_resolution_policy_sha256` and
`legacy_resolution_historical_policy_pins`, may only be absent or empty (`null` for the first, `[]` for the second): a config that names a policy is
refused with `adoption_config_names_policy`, before the lock, the backup and any write. Anything else that does not fit is
`adoption_config_invalid`.

The disable marker `<root>/.adoption-disabled-v1.json` is only read and hashed, never removed. `report.gate.state`:

| state | meaning | apply |
|---|---|---|
| `disabled_no_config` | no `--config` given | refused |
| `disabled_by_config` | `adoption` is `disabled` | refused |
| `disabled_by_marker` | marker present but not pinned, or pinned to different bytes | refused |
| `marker_binding_mismatch` | config pins a marker that is no longer present | refused |
| `disable_marker_unreadable` | marker exists but cannot be read safely | refused |
| `enabled` | enabled, and no marker present or pinned | allowed |
| `enabled_marker_superseded_by_config` | enabled, and the pin matches the marker bytes exactly | allowed |

Apply reads the config and the gate a second time under the records-root lock. If either changed, it is refused with
`adoption_gate_changed`. A refused apply writes nothing.

## What happens to each receipt

| state | condition | apply |
|---|---|---|
| `new` | no `mail_messages` row for `(account, folder, uidvalidity, uid)` | saved, unless it is a coded gap |
| `complete` | the ledger holds exactly these rows, every stored original still hashes to its digest, every preserve stage is `done` | nothing (`already_adopted`) |
| `incomplete` | the rows match, but a preserve stage is not `done` (a crash or failure after the rows were written) | resumed |
| `identity_*` | the message is saved, but the receipt, a row or a stored file differs | refused, nothing written, earlier evidence untouched |

Nothing is repaired or rewritten. The first difference gives the code:

| code | meaning |
|---|---|
| `identity_message_id_mismatch` | the row does not carry the canonical message id, or its identity columns differ |
| `identity_eml_changed` | the receipt declares another message file |
| `identity_attachment_set_changed` | an attachment was added, removed or doubled |
| `identity_receipt_changed` | other receipt bytes, even when they mean the same |
| `identity_evidence_unreadable` / `identity_evidence_mismatch` | the stored evidence cannot be parsed, or has other fields or values |
| `identity_occurrence_mismatch` | the set of occurrence rows is not the expected one |
| `identity_locator_changed` / `identity_parent_changed` | a row names another place in the message, or another parent |
| `identity_verification_receipt_missing` / `identity_verification_receipt_changed` / `identity_verification_path_changed` | the stored receipt copy is gone, a symlink, changed or named elsewhere |
| `identity_original_missing` / `identity_original_*` | an original has no declaration, or one that a save refuses |
| `identity_original_blob_missing` / `_unsafe` / `_changed` / `_unstable` / `_invalid` | the stored file is gone, not a plain file, has other bytes, changed while it was read, or its digest is malformed |
| `identity_mail_row_changed` / `identity_mail_row_unverifiable` | the message row differs from its headers, or these cannot be read |

Only `export_receipt_path` may differ: the same receipt bytes may lie at another path.

The positions of a plain receipt's attachments are read from the ledger's own rows, whose ids are made of them. The
stored message is parsed only when something differs. So a row whose id and position were both rewritten to agree, or
two attachments of one message whose files and evidence were exchanged, is not noticed here. The intake catalog
(`intake/intake.sqlite`) is not asked about saved mail and gets no row of it. It holds the quarantine list, and without
it the run is refused (`intake_missing`).

## What a save does

For each message, in this order; every step is on the disk before the next one starts:

1. The quarantine list is asked. Nothing of a listed message is copied.
2. The message and its attachments are copied from the export, hashed, compared with the receipt and with the parts of
   the message, and put into `intake/blobs/` under their hash. `intake/writer.lock` is held until step 4 is done.
3. A copy of the receipt goes to `intake/verification-receipts/`.
4. All rows are written in one transaction, in which the check of saved mail must find exactly this message.
5. Each original gets its preserve stage: evidence, claim, receipt.

A run that was stopped leaves at most files without a row, or a message whose preserve stage is open (`incomplete`).
The next apply takes both up where they are. A message that fails does not stop the others.

A run that a dead process left `running` is reported as `unfinalized_runs`; apply marks it `interrupted`
(`recovered_runs`). If that process held a preserve lease, the resume fails until the lease ends (300 s); a later apply
completes it.

## Coded gaps (G decision 2026-10-19)

A `new` receipt that a save would refuse is a coded gap: it is never passed to `Store`, starts no backup and no run,
leaves no file and no row, and is counted by code in every report. An unfinished message that a resume would refuse is
counted the same way. In this order:

1. The message file of a plain receipt: it is opened without symlinks, checked against its declared size and hash
   (`source_unreadable`, `source_size_mismatch`, `source_hash_mismatch`) and parsed as a save does
   (for example `unsupported_rfc822_part`).
2. The originals: `original_scope_unresolved`, `original_scope_not_in_scope`, `original_bytes_conflict`,
   `original_storage_elsewhere`. Then `canonical_occurrence_conflict`: another row, for example of an old import, already
   names the place of this message in the mailbox.
3. What a save asks before it writes: every file of the export against the receipt (`source_*`,
   `mail_delta_io_or_ledger_error`), the receipt against the parts of the message (for example
   `unlisted_mime_attachment`, `rfc822_missing_receipt`, `mail_wire_receipt_mismatch`), the quarantine list
   (`quarantined_hash`, `quarantined_path`) and the size of the headers (`mail_header_bound`).

Three codes are accepted and do not block (`ACCEPTED_GAP_CODES`). Every other code is also in `unaccepted_coded_gaps`
and blocks.

- `original_scope_unresolved`: an earlier import only declared this original. Mail never settles such a declaration;
  the message stays a reported gap until that original is settled. `document-import` can do that for a pdf, xlsx or csv,
  `legacy_adoption` for the formats it lists, and neither takes a message file (eml, msg).
- `unsupported_rfc822_part`: a message inside the message.
- `delivery_status_report`: a valid mail-server bounce (RFC 6522/3464) of our own letter. The returned letter must be
  identical to the one copy in our own Sent folder, no part may carry a file, and the message's sha256 must be in
  `REVIEWED_DELIVERY_REPORTS`: a person has read its free text and found only a mail-server notice. Add a digest only in
  a reviewed change that says who read it and what it holds. Until then a bounce blocks as `ambiguous_inline_body_part`.
  `_is_delivery_report` holds the exact rule.

## Dry run, lock and crash recovery

The dry run changes no file, not even a `-shm` beside a database. With a non-empty WAL or a rollback journal it refuses
before it opens anything (`ledger_wal_not_checkpointed`, `intake_wal_not_checkpointed`, exit 2); a file that changes
during the read gives `ledger_changed_during_read` or `intake_changed_during_read`.

Apply holds the records-root lock (`root_locked` if another writer has it) and first, after a backup, lets SQLite recover
a non-empty WAL (`ledger_wal_recovered`). If the WAL stays, a writer outside the lock is live: `ledger_active_writer` or
`intake_active_writer`. With nothing pending and no dead run, apply starts no run and leaves every byte as it was.

## Report (counts, codes and hashes; no path, account or header)

`receipts == already_adopted + pending_messages + coded_gap_messages + sum(identity_conflicts)`, and
`new_messages == eligible_new_messages + coded_gap_messages`. A report that breaks the first is refused
(`adoption_count_mismatch`).

| key | meaning |
|---|---|
| `mode`, `source` | `dry-run` or `apply`; always `mail-history` |
| `receipts` / `attachments` | every valid receipt of the export, whatever its state |
| `already_adopted` | `complete` receipts |
| `new_messages` / `new_attachments` | `new` receipts: eligible ones and coded gaps |
| `eligible_new_messages` | `new` receipts without a coded gap |
| `coded_gap_messages` / `coded_gap_attachments` / `coded_gaps` / `unaccepted_coded_gaps` | see above |
| `incomplete_messages` | `incomplete` receipts |
| `pending_messages` / `pending_attachments` | eligible `new` and `incomplete`: what an apply would do |
| `identity_conflicts` | refused messages, by code |
| `unfinalized_runs` | runs a dead apply left open |
| `gaps` | receipts that could not be loaded, by code; `duplicate_receipt_identity` is one |
| `gate` | `state`, `open`, `marker_present`, `marker_sha256` |
| `adopted_messages` / `adopted_attachments` / `resumed_messages` / `failures` | what this apply did; failures by code |
| `backup_bytes` | apply only: size of the backup; `0` if nothing was to be written |
| `run_id`, `recovered_runs`, `ledger_wal_recovered` | only when they apply |
| `after` | apply only: the counts again, with the messages of this apply looked at again under the lock |

Exit `0`: clean, accepted coded gaps may be present. Exit `2`: refused, `{"status": "refused", "code": ...}`.
Exit `3`: something blocks: `failures`, `gaps`, `identity_conflicts` or `unaccepted_coded_gaps`; a dry run with
incomplete messages or open runs; an apply whose `after` still has work or conflicts; a refused recovery. Zero adopted
messages alone never means success. After exit 3 change nothing by hand: run it again only for a passing cause, such as a
live lease; never edit the ledger or the intake catalog, and never delete the marker.

## Check on a copy

Run the dry run on a frozen copy of `processing-v1/` and `mail-history/`:

    python3 -m campaign_tool.records adopt-mail --root <copy>/processing-v1 \
        --mail-history <copy>/mail-history --config <owner-only config>

It writes nothing and prints the counts above; compare them by hand with what you measured on the copy. The command does
not check that the folder is a copy, so leave `--apply` out. Which config is final, and whether adoption stays enabled,
is G's written decision.

## Tests (synthetic only)

    python3 -B -m unittest tests.records.test_mail_adoption tests.records.test_mail_path_parity tests.records.test_original_store \
        tests.records.test_mail_adoption_regression tests.records.test_mail_adoption_recovery \
        tests.records.test_mail_adoption_bindings tests.records.test_mail_adoption_coded_gaps tests.records.test_adoption_one_pass
