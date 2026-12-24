# Engine switch check, schedule, and what a save leaves in the ledger

The runner that this page was written for (`python -m campaign_tool.records.runner`) is gone. `campaign_tool.records.run_orchestrator`
does the daily run, started by `run-records.sh`; `records adopt-mail` saves mail ([RECORDS-MAIL-ADOPTION.md](RECORDS-MAIL-ADOPTION.md)).

## Pre-switch dependency, stage-flag and form check

Before an engine re-pin, run `python -B -m campaign_tool.records.preswitch --plan PLAN.json`
**inside the intended interpreter** (for example, the existing container venv).
This reads the stage import closure without importing the analysed code, checks only
module/verb `--help` and the plan's flag names (never executes a stage), and executes
`classify_form` on tiny synthetic files with OCR off/on. Missing dependencies pass
only at reviewed `preswitch_inventory.json` sites whose exact function fingerprint
matches and whose named test exercises dependency blocking; changed own-tree entries
fail `STALE`. `--engine-root DIR` checks another source tree using the running
interpreter's installed packages, exempts nothing for changed inventory entries, and
skips the form probe. Without `--plan`, the stage-flag check is skipped. `--json`
returns schema version 1 with checks A/B/C (`status`, `rows`) and `overall`; output
contains codes and source identifiers only. Exit 0 means these checks passed, 1 a
failure, 2 invalid usage. All synthetic writes are removed with a private temporary
directory. This does not validate record coverage, legal conclusions, live path
bindings, OCR execution or permission to switch; retain rehearsal and human gates.

## Schedule

`deploy/records-runtime/render.py` writes the systemd units of the daily run (deploy/records-runtime/README.md).
`campaign_tool/records/schedule.py` holds the calendar (default Mon..Fri 07:00 and 15:00 `America/Los_Angeles`; a weekend has no
slot) and derives health from it and the ledger's `runs` rows: per due slot `ok`, `late` (inside the 45-minute grace), `missed`,
`failed`, `stalled` (started, never finalised), `gaps`, `held` or `before_first_run`.

## What a save leaves in the ledger

`Store` in `campaign_tool/records/original_store.py` saves mail and dropped documents.

- Run: `start_run` adds the row, or takes up the same open run. `finish_run` closes it once; the same result again changes
  nothing, another result or another binding (version, image, config, code, mode) is refused. `recover_run` marks the run of a
  dead process `interrupted`, only under the lock that the process held. No status says that a mailbox is complete.
- Message: `mail_messages` holds account, folder, UIDVALIDITY and UID, and the headers of the stored message itself, never
  those of the receipt. `account_provenance_status` is always `configured_namespace_unattested`. The header block may have
  64 KiB, a Message-ID 4 KiB; a missing or repeated Message-ID stays empty.
- Preserve stage: its content is a small `preservation-evidence-v1` envelope (hash, length and place of the original, hash of
  the receipt copy, occurrence ids), not the original, so an original may be larger than the 4 MiB of stage content. Original,
  receipt copy and envelope have three different hashes; none stands for another.
- Every later stage stays `pending`. A saved original is not extracted, reviewed or cleared for publication.
