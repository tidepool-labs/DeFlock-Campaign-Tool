# Records analysis lane: review-config bootstrap (DFGL-06B)

`records analysis-config --root R --slug S [--check-only]` turns one operator-written agency profile and the agency's synced record
text inputs into a complete `flock_review` CONFIG at `R/agencies/S/review-config.json`, then runs `flock_review --check` in process.
It prints one outcome code: `CONFIG_WRITTEN`, `CONFIG_UNCHANGED`, `PROFILE_MISSING`, `PROFILE_INVALID`, `CONFIG_INVALID <first config field>`
or `ROOT_REFUSED`; `--check-only` prints `CONFIG_PENDING` instead of writing. A failing check leaves the previous config in place.
The root must be outside the repository and must not look like a flock store (top-level `LAW.csv` or `agencies/*/FACTS.csv`).
`review.run_date` is kept from an existing config (a new date only when none exists), so new records re-run only the facts stages.

## Analysis-root layout (host-owned, mode 0700, outside the repo)
```
<root>/
  profiles/<slug>.json                    operator-written, records-review-profile-v1
  .analysis/LANE-ON, analysis-ledger.jsonl, needs-model.json, runs/<run_id>/, packet-outbox/
  agencies/<slug>/review-config.json      written by analysis-config
  agencies/<slug>/review/                 review.out
  agencies/<slug>/review/inputs/records/<original_sha256>.txt + MANIFEST.csv (file,orig_sha256)
  agencies/<slug>/review/inputs/SOURCES.csv
  agencies/<slug>/review/{facts,rules,compare}/
```

## Profile `records-review-profile-v1` (operator JSON, no secrets; unknown keys are `PROFILE_INVALID`)
`schema`, `records_agency_id`, `slug`, `fact_agency`, `agency_name`, `portal`; `review` {`method_dir`, `method_python`, `added_by`,
optional `roster_doc_id`, `ocr_log_doc_ids`, `training_join`, `region_config`, `verify_sample`}; `rules_intake` {`law_specs`,
`policy_specs`, `extra_specs`, `f2_law_map`, `sources`} (copied as-is); `compare_f3` {`applicability`, optional `golden`}; optional
`not_posted_analysis_only_ids`, `log_doc_ids`. See `tests/fixtures/records/analysis-profile.json`.
`profiles/morro-bay.json` is the candidate profile for Morro Bay, derived from the agency-review method file `agencies/morro-bay.yaml`; the operator copies it to `<root>/profiles/` (the repo changes nothing live) and sets `portal` to the agency's real portal host in that copy (the committed value is a placeholder: the public scan refuses portal hostnames), and `--check` (the default, so no flag is needed) prints `CONFIG_WRITTEN` for it and `PROFILE_MISSING` for a slug with no profile; `rules_intake.added_by`/`added_at` are optional and default to `review.added_by` and the run date.

## Scaffolding a new agency profile (FLK-CMP-2)
`records analysis-config --scaffold --root R --slug S --records-agency-id ID [--campaign-root C]` exclusively creates
`R/profiles/S.json.candidate` (0600, `profiles/` 0700) from the one `content/agencies.json` entry of campaign C whose `agency_id` is
ID. C is the explicit `--campaign-root`, else the absolute one-line path in `R/.campaign-root` (operator-made; never inferred), else
`SCAFFOLD_CAMPAIGN_REQUIRED`. `agency_name` and `fact_agency` both take the campaign's agency name (review `fact_agency` by hand);
nothing else is copied. `portal`, `review.method_dir`, `review.method_python`, `review.added_by`, `rules_intake.law_specs`,
`policy_specs`, `f2_law_map` and `compare_f3.applicability` are `null` placeholders. Outcomes: `PROFILE_SCAFFOLDED` or `SCAFFOLD_EXISTS`
(any entry already at `S.json` or `S.json.candidate`: never overwritten), `SCAFFOLD_AGENCY_MISSING`, `SCAFFOLD_AGENCIES_INVALID`,
`SCAFFOLD_SOURCE_UNAVAILABLE`, `ROOT_REFUSED` and similar fixed codes.

`--check-only` with no live profile reads the candidate: `PROFILE_INCOMPLETE <sorted dotted fields>` while any placeholder remains,
`PROFILE_CANDIDATE` once complete (still not a live profile, no CONFIG). The default/`--check` mode ignores candidates and the analysis
bridge never reads them, so a candidate enrols nothing. Promotion is the operator's own step: fill and review the candidate, then
copy it to `S.json` only when none exists; `--check-only` then gives `CONFIG_PENDING` and `--check` writes the CONFIG.

## Export (DFGL-06A, container side)

`records analysis-export` is a read-only command that runs inside the records container. It exports, per
settled run, the DFGL-05 analysis-ready manifest and a locator-marked text copy of each ready record, so the
review lane (DFGL-06/06B/07, host side) can work from hash-bound text without touching the project. It never
copies originals, mail, approvals or credentials, never writes inside the project, and starts nothing. Text
derivatives are review-required; exporting them is not a review.

```
records analysis-export --project P (--run RUN | --after RUN|- [--max-runs N]) (--out DIR | --stdout)
```

- **Runs.** Only ids matching `run_<YYYYMMDDTHHMMSSZ>_<8 hex>` count; proof and console folders are ignored. A run
  is *settled* when its `outcomes/analysis-ready.json` exists or a lexically later `run_*` folder exists.
  `--after RUN` (`-` = from the first) walks later runs in id order and stops at the first unsettled run, so a
  later run is never exported before an earlier one (at most `--max-runs`, default 5). `--run` exports one
  settled run (`EXPORT_RUN_UNSETTLED`, exit 3, otherwise).
- **Folder per run** (`<run_id>/`): `analysis-ready.json` (byte copy); `texts/<original_sha256>.txt` (0600; one
  `[[PAGE n]]` block per page, unit text in ordinal order) only for a record whose text state is `text_reviewed`
  or `ocr_flagged` (DF2007-07) and whose current extraction units are all paged and hash-bound, or the
  native locators described below; `TEXTS.csv`
  (`original_sha256,agency_id,request_id,pages,text_sha256,state,received_at,received_at_source`, plus a ninth column
  `page_flags` only in a run export that holds at least one flagged record: compact JSON such as
  `{"1":"read_with_flag","3":"read_with_flag"}`, `{}` on the other rows; a run with no flagged record keeps the exact
  eight-column bytes); `EXPORT.json`
  (`records-analysis-export-v1`, `schemas/records-analysis-export-v1.json`; sha256 of every other file; written
  last).
- **Native locators (private analysis only).** For a `text_reviewed` record, a complete hash-bound extraction
  with only `page_locator_unavailable` can instead use `[[LINE n]]` for text, `[[RECORD n]]` for CSV (including
  the header as record 1), or `[[SHEET "sheet name" ROW n]]` for spreadsheets. Sheet names are JSON strings;
  workbook sheet metadata is not a text row. Units stay in extraction order; a literal source line that
  matches a header is indented by one space so it stays text. Mixed or unknown locators, any other diagnostic,
  or reusing a locator for two text units refuses the whole record. Existing extraction bounds and the
  64 MiB export member bound apply; there is no partial text. In private review, cite the locator shown in
  the text block, not its cache index. `pages` stays empty in `TEXTS.csv` and `SOURCES.csv`: a row or line is
  never presented as a page. Retained runs are not rewritten.
- **Flagged pages (DF2007-07).** Each current review-required OCR page goes through `ocr_review.page_use_allowed` against the
  read-only snapshot and the exact review bindings when the export is built (a manifest string alone cannot bypass a rejection
  or a binding that changed since its decision). An unreviewed page at confidence 80 or more is `read_with_flag`: its header is
  written `[[PAGE n FLAGGED]]` and it is listed in `page_flags`. Under 80, no confidence, a rejected page, a broken review
  chain or any other denied page exports no text for the record (`TEXT_NOT_READY`); there is never partial text. A flag is
  not a review: confirmation happens only through the OCR review queue and reaches the analysis host in a later run's export.
- **States.** `exported`, `TEXT_NOT_READY` (any other text state, including OCR text not yet visually checked)
  or `EXTRACTION_UNAVAILABLE` (no current, complete extraction). A not-ready record has a row and no text file.
- **Dates.** `received_at` and `received_at_source` are copied from the same run's `received-items.json` item with
  that sha256, agency and request, and are empty when that item is absent or has `null`; they are never derived
  from file times or the run time.
- **Missing manifest.** A settled run with no usable `analysis-ready.json` (absent, unparseable or for another
  run) is exported as a marker folder holding only `EXPORT.json` with `analysis_ready: "missing"`; the host
  records it as `ANALYSIS_READY_MISSING` and never skips it silently.
- **Output.** `--stdout` writes an uncompressed POSIX tar (regular files only, mtime 0, uid/gid 0, sorted names)
  so container-owned files reach the host through the container pipe; `--out DIR` (outside the project) writes
  the same folders 0700/0600 by temporary folder and rename, and an existing folder is left alone only when every member
  (names, bytes, modes, no extras or links) matches the new export, otherwise `EXPORT_OUT_EXISTS`. `--out` is held
  as an open directory (never followed through a symlink, checked outside the project, missing parts made through it)
  from before the first write to the last.
  Two exports of the same runs are byte-identical.
- **Safety.** The ledger is read with the same immutable read-only snapshot as the outputs stage. A project
  without `processing-v1/ledger.sqlite` is refused (`EXPORT_NO_LEDGER`); a busy ledger exits 75 with
  `EXPORT_LEDGER_BUSY` and no output. Symlinked run folders are refused. stderr carries codes and counts only,
  never record text.

## Receipt, retention and replay (DFGL-06, host side)

```
records analysis-sync --root R --receive (DIR | --tar FILE|-)   # receipt only
records analysis-sync --root R [--dry-run]                      # replay every pending run x agency pair
records analysis-sync --root R --last-received | --pending
```

- **Receipt cursor.** `--last-received` is the newest run id retained in `R/.analysis/runs/<run_id>/` (or `-`). Folders are received
  in id order; a folder is retained only when `EXPORT.json` (`records-analysis-export-v1`) matches every file's sha256 and every
  `exported` TEXTS.csv row matches its text. `EXPORT_INVALID` stops receipt there, so the cursor never jumps a gap and the next
  cycle re-exports from it. Tar members must be regular files with the 06A names, at most 64 MiB each. A retained id arriving
  again is `RECEIVED_UNCHANGED` (same bytes) or `EXPORT_CONFLICT` (different bytes; the retained copy is never touched).
- **Retained run store.** `.analysis/runs/` is append-only (dirs 0700, files 0600, temporary folder then rename, never overwritten,
  never pruned by code). Its `analysis-ready.json` is the copy DFGL-10 reads for `law_package` and per-record metadata.
- **Replay.** Every call walks the retained runs in id order; each run x agency pair without a final ledger outcome is placed:
  the agency profile is found by `records_agency_id` (`PROFILE_MISSING` when no profile names it; `PROFILE_INVALID` when the
  matching profile's `slug` is bad or differs from its file name, or any profile file is not a readable JSON object),
  `texts/<sha>.txt` goes to
  `agencies/<slug>/review/inputs/records/<sha>.txt` (different existing bytes are `TEXT_CONFLICT`, never overwritten, except that a
  difference only in the `FLAGGED` token of whole `[[PAGE n]]` header lines is an annotation: the existing input keeps its
  export-time marker and the newer `SOURCES.csv` row syncs), `MANIFEST.csv`
  gets one `(file, orig_sha256)` row per sha, `inputs/SOURCES.csv` one row per `(sha, run_id)` carrying `received_at` and
  `received_at_source` verbatim, then `analysis-config` rebuilds the CONFIG (`CONFIG_INVALID`). `PROFILE_MISSING`,
  `PROFILE_INVALID`, `TEXT_CONFLICT`
  and `CONFIG_INVALID` stay pending and retry every call (a new ledger line only when the code changes); `SYNCED`, `UNCHANGED`,
  `NO_AGENCIES` and `ANALYSIS_READY_MISSING` are final and never processed again.
- **Ledger** `.analysis/analysis-ledger.jsonl` (0600, append-only): `receive` lines (`RECEIVED`, `RECEIVED_UNCHANGED`,
  `EXPORT_INVALID`, `EXPORT_CONFLICT`) and `sync` lines (`run_id`, `agency_id`, `slug`, `outcome`, `new_texts`, `config`, `at`).
- **Output and limits.** stdout carries ids, codes and counts only. `--dry-run` writes nothing (`WOULD_SYNC` for placeable pairs).
  Exit 0 when nothing is pending and no receipt was refused, 1 otherwise. A `PROFILE_MISSING` pair (an agency with records in
  analysis-ready but no analysis profile: not enrolled yet) does not count as pending for the exit code: it still retries every
  call, `--pending` lists it, and `SYNC_DONE pending=N profile_missing=M` counts it apart. Released documents filed under a
  request (`release_acquired`) bring agencies into analysis-ready that may have no profile, and they must not fail every cycle.
  A `PROFILE_INVALID` pair (a damaged enrolment) counts as pending and fails the exit code.
  A root inside the repository or shaped like a flock
  store is `ROOT_REFUSED`. The command never writes a fact and never calls `flock_facts` or a model.

### Reconciling a verified correction to a flagged one-page input

Ordinary sync still returns `TEXT_CONFLICT` for a changed page body. A page exported with
`[[PAGE 1 FLAGGED]]` can later receive a verified OCR correction. The analysis operator
can replace that one derived input with the corrected bytes from the retained run.
Use the standalone `deploy/records-runtime/reconcile_ocr_input.py` from a reviewed release.
No engine switch is needed for this operator command.

First check the original, the correction and the verdict from the second model.
Obtain the SHA-256 pins independently from the console and analysis receipts for the
same run. Use absolute paths to the private analysis root and the sealed directory
that `current` points to. Run as the analysis service user on the host.

```sh
python3 -I -B "$TOOL" --root "$ANALYSIS_ROOT" --slug "$SLUG" --original "$ORIGINAL_SHA256" \
  --console "$SEALED_DIR" --console-sha256 "$CONSOLE_MANIFEST_SHA256" \
  --analysis-sha256 "$ANALYSIS_MANIFEST_SHA256"
```

The tool takes the analysis and agency review locks. It checks the pending conflict,
the original flagged input and its source history, the current complete corrected page,
and the matching single-page analysis export. It saves a private, content-addressed
backup in `.analysis/ocr-backup-<receipt>.json` before replacing the input. Keep the
printed receipt for undo. On interruption compare the input with the two digests in
that backup before deciding whether any recovery is needed.

Read back `SYNCED` and zero pending conflicts on the next ordinary analysis cycle.
The normal inventory and review stage fingerprints still apply. Check the outstanding
model work separately. The command cannot mark a review complete, clear a citation
hold, change a retained export, append a ledger entry or approve a finding.

To restore the previous input while the replacement still matches the receipt, run

```sh
python3 -I -B "$TOOL" --root "$ANALYSIS_ROOT" --slug "$SLUG" --original "$ORIGINAL_SHA256" --undo "$RECEIPT"
```

Undo preserves sync history. A mismatch with the latest synced text holds citations
and a later export can report the conflict again. Other conflicts still need individual
investigation.

### Opt in to private derived counts (release owner only)

After the reviewed engine is installed, bind a counts receipt only for the agency
that released the original. Independently check the release request and item, the
original digest against custody, and both counts against the approved derivative
before pinning the receipt. The engine checks the declaration and the exact receipt
bytes; it does not authenticate the reviewers or open the original workbook.

The receipt is a single UTF-8 JSON object (4 KiB max) with exactly these fields:

| Field | Value |
| --- | --- |
| `schema` | `flock-derived-counts-v1` |
| `agency_slug` | The exact report slug |
| `release_request` | Uppercase request reference, e.g. `REQ-202` |
| `release_item` | Item number in that release (integer 1–9999) |
| `original_sha256` | SHA-256 of the original workbook, 64 lowercase hex characters |
| `analyst`, `reviewer` | Distinct private role-holder identifiers (1–40 lowercase letters, digits or hyphens, starting with a letter) |
| `workbook_rows`, `distinct_recorded_organization_labels` | Integer counts: 0 ≤ labels ≤ rows ≤ 1,000,000,000 |

Keep the receipt and the approval in private storage, not in records inputs, report
outputs or git. Use an absolute canonical `.json` path to a regular file with mode
`0600`. Back up the one agency's private profile. Set its top-level
`private_report_derived_counts` to `{"file": "<absolute path>", "approved_sha256": "<SHA-256 of exact receipt bytes>"}`.
Run `records analysis-config --root R --slug SLUG` to regenerate that agency's config
and run the ordinary `records-analysis` cycle. For an unmanaged single-agency config,
the same top-level declaration works with `tools/flock_report.py build CONFIG`.

Read back `tools/flock_report.py check CONFIG` (`state=current`), one private derived
citation, workbook rows and distinct recorded organization labels (not distinct
agencies or searches). The citation digest identifies the approved receipt, which
in turn binds the original hash and release item without exposing the held workbook's
digest or native ID in the report. Confirm the native hold, findings/verdicts and
other reports are intact. Never add this evidence to native inputs or public packets.

To undo, restore the profile (or remove just the declaration), regenerate its config,
rerun the cycle and check that the private section and citation are gone. The existing
report-stage supersession keeps old drafts private; do not delete the evidence or
edit prior reviews. A missing, invalid or changed receipt is not current; do not
repin it without independent approval.

## Tick and model handoff (DFGL-07f, host side)

```
records analysis-tick --root R [--max-agencies N=20] [--dry-run]
```

- **Gate.** Without `R/.analysis/LANE-ON` the command prints `ANALYSIS_LANE_OFF`, exits 0 and writes nothing. The operator creates that file;
  the command never does. A root inside the repository or shaped like a flock store is `ROOT_REFUSED` (exit 1).
- **Advance.** For each `agencies/*/review-config.json` (sorted, at most `--max-agencies`) it reads `flock_review.py status CONFIG --json`
  and, when the key below moved, runs `flock_review.py run CONFIG` (a subprocess of the engine checkout's own tool; a missing tool is
  `ERROR REVIEW_TOOL_MISSING`) and reads the status again. No model runs; every wait stage stays a wait until a model card writes its
  files and calls `flock_review.py mark`.
- **Outcome per agency** (one line each in `.analysis/analysis-ledger.jsonl`, `kind: tick`, with `status_sha256`, `config_sha256` and
  `review_sha256`): `WAITING <stage>` (the DAG stopped at a wait), `DONE`, `ADVANCED <from>→<to>` (stopped at a non-wait stage),
  `UNCHANGED`, `ERROR FAILED <stage>`, `ERROR LOCKED`, `ERROR CONFIG`, `ERROR REVIEW_TOOL_MISSING`.
- **UNCHANGED key.** The status document, the config and the review state (the bytes of `compare.facts` FACTS.csv followed by its sibling
  FACT-REVIEWS.csv, `missing` for an absent file) all equal the agency's last non-error ledger line: only `status` runs. A human review
  changes the review state, so the next tick runs the DAG (only `report` reruns) and the tick after is `UNCHANGED`. Errors are never
  `UNCHANGED`: a failed stage is retried each tick, and a held `.review/LOCK` (a model card is marking) is `ERROR LOCKED` (exit 0).
- **Output.** `<slug> <outcome>` per agency (an `UNCHANGED` line adds the wait it still sits at) and
  `analysis: A advanced, W waiting for a model, D done, E errors`. Exit 0 unless an `ERROR` other than `ERROR LOCKED`. `--dry-run` runs
  `status` only and writes nothing (`WOULD_RUN`).
- **`.analysis/needs-model.json`** uses `records-needs-model-v1` (see `schemas/records-needs-model-v1.json` and
  `docs/examples/needs-model.example.json`). Each tick atomically rewrites this private file (0600) with one entry per valid wait.
  The file contains identifiers, families, hashes and root-relative paths. Record text stays out.
  `role` is `verify` for `verify` and `f4`, otherwise `author`. The `f3-findings` mark supplies `author_family`, falling back to
  `assess`, then null. Only `f4` carries the `verify` mark's provider in `verify_family`.
  `flock_review.py mark` refuses a `verify`/`f4` mark from the author's family (exit 3), so that wait stays open.
- **Path checks.** The agency directory must match the config slug and review directory. The tick checks the complete list
  for the current stage even on `UNCHANGED`. Only `fact-drafts` includes `inputs/SOURCES.csv` from the agency review.
  Draft names start with a letter, digit or underscore and may also contain spaces, periods and hyphens. The tick supplies
  `facts/drafts/*.yaml` when there are no drafts. A mismatched config, changed config during the tick or invalid wait path
  produces `ERROR CONFIG` or `ERROR WAIT_PATH`. The tick omits that agency, keeps other valid waits and retries next time.
- **Shared rule references.** The `rules-read` list must match the current operator profile. When all inputs have portable
  names under the root's `inputs/` directory, the tick lists them. Otherwise it prints `LOCAL_REVIEW_ONLY` and keeps
  the wait with `wait_files: []`. Do not dispatch a worker for an empty list. Review the original inputs locally through the
  agency config before marking the stage. The normal mark still requires the complete set of files.

## Finding packets in the host outbox (DFGL-07g)

After an agency's tick outcome leaves the DAG at `DONE` (also on an `UNCHANGED` tick), `analysis-tick` rebuilds that agency's packets every cycle
and prints one `<slug> PACKET_*` line (and one `kind: packet` ledger line) holding ids, codes and counts only:

- **Joins.** Each `PUBLIC-OK.csv` row is joined by `finding_id` to the F3 run's `FINDINGS.csv`. Facts are read once with
  `flock_facts.read_reviewed` (shared lock): a pending journal holds every finding `EVIDENCE_REVIEW_TXN_PENDING`, an invalid or raw-edited review
  log `EVIDENCE_REVIEW_STATE_INVALID`. A cited fact must exist (`EVIDENCE_FACT_MISSING`), be `checked` (`EVIDENCE_FACT_UNREVIEWED`,
  `EVIDENCE_FACT_DISPUTED`) and be a `record` whose `source_sha256` is in `SOURCES.csv` (`EVIDENCE_SOURCE_UNKNOWN`).
- **Documents.** One per cited source sha; `date_received` is the first 10 characters of the earliest `received_at` (not `YYYY-MM-DDT…Z` →
  `EVIDENCE_DATE_UNAVAILABLE`; never a file or run time). `request_id` is the common `request_id`, else empty. Provenance `run_id`,
  `received_at` and `received_at_source` all come from that same earliest row.
- **Law.** The newest retained `analysis-ready.json` listing the agency names the package (a run with no `analysis-ready.json` is skipped; an unreadable one is `EVIDENCE_LAW_UNAVAILABLE`); `campaign_tool.law.load_package` must report the same
  status (`EVIDENCE_LAW_UNAVAILABLE`, `EVIDENCE_LAW_MISMATCH`). Citations (all `verified`) are one per checked fact plus the citation of each
  `verified` rule of a `reviewed` package; every other rule id and every policy ref goes to `provenance.withheld_*`. A draft package adds the
  `Research draft - not legal advice. The <id> law package is draft and unreviewed.` note to the text.
- **Pre-validation.** Each packet passes `public_packets.clean` unchanged (`EVIDENCE_REFUSED <code>`, `EVIDENCE_TITLE_INVALID`,
  `EVIDENCE_AGENCY_INVALID`); the text is never rewritten. Nothing here approves or publishes: G's signature remains the only approval.
- **Cited pages (DF2007-04).** After every check above, each cited fact's `page` must be a positive integer written canonically (`2`, never `0`, `p2`, `+2`, `02`, `2.0`, empty) that
  is no larger than the page count in the earliest-received `SOURCES.csv` row of that record (the synced `TEXTS.csv` `pages`). A malformed page or one above the count holds the
  whole finding `EVIDENCE_PAGE_OUT_OF_RANGE`; a missing, empty or non-positive count holds it `EVIDENCE_PAGE_COUNT_UNKNOWN` (page syntax is judged first, then unknown counts, then bounds).
  Nothing is repaired or invented, and a valid packet's bytes and key are unchanged.
  **Row and line records** have an empty `pages`: their bound is the number of locators in the analysis input whose bytes hash to that
  `SOURCES.csv` row's `text_sha256` (a fact's `page` n is the n-th), and the citation names the locator itself
  (`record <12 hex> sheet "name" row n (<fact>)`, or `record n` / `line n`), which the import re-checks against the current extraction.
  A missing or different text stays `EVIDENCE_PAGE_COUNT_UNKNOWN`. G's review and the later publication approval are unchanged.
- **Flagged pages (DF2007-07).** After the page check and before the finding review, a finding that cites a page whose latest synced export marked it `read_with_flag` is held
  `EVIDENCE_PAGE_UNCONFIRMED`, until a later run's export shows that page confirmed and the next tick re-reads it (the finished review DAG is not rerun; a `SOURCES.csv` row for the new run changes the packet key).
  The latest observation is the newest retained run whose sync outcome for the agency is `SYNCED` or `UNCHANGED`, ordered by run id (never by mail date); failed, pending or conflicting runs clear nothing, and
  evidence that is malformed or whose text differs from the analysis input beyond header annotations holds conservatively. A flag on another page of the same record does not hold the finding. Hold order:
  existing checks, then `EVIDENCE_PAGE_OUT_OF_RANGE` / `EVIDENCE_PAGE_COUNT_UNKNOWN`, then `EVIDENCE_PAGE_UNCONFIRMED`, then `FINDING_UNREVIEWED` / `FINDING_REJECTED` / `FINDING_REVIEW_DEFERRED`.
- **Links and ids in a finding (AGE-893).** A finding whose title, claim or citation holds a web address or a 32-character (or longer) hex id is refused
  (`EVIDENCE_REFUSED privacy_lint`), as the old publishing gate refused it. `approve` re-runs the whole packet check on the stored packet, so one proposed
  under older rules is refused there. Not covered here: the old gate's hold on a record with an unfinished redaction.
- **Outbox.** `.analysis/packet-outbox/<slug>-<key[:12]>.json` (0600, atomic, schema `records-analysis-packet-v2`: `agency_id`, `slug`, `key`,
  `inputs` hashes, `packets[]` of `{packet, provenance}`, `held[]` of `{finding_id, code, ids}`), written only when `packets` is non-empty and
  the key is new. Outcomes: `PACKET_STAGED <file> n=<packets> held=<held> <code>=<n>…`, `PACKET_UNCHANGED`, `PACKET_NOTHING_OK`, `PACKET_ALL_HELD`.
  `--dry-run` computes and prints but writes no file and no ledger line.

## Importing outbox packets (DFGL-07h, container side)
`records analysis-packets-import --project P (--from DIR | --from-tar -)` reads DFGL-07g outbox files (regular files named `<slug>-<12 hex>.json`, ≤ 1 MiB; anything else is `IMPORT_INVALID`)
and calls only `public_packets.propose`; it never calls `approve`, `decide`, `write_change`, `enable`, `turn_off` or `init`, so each verified finding waits as one
`proposed` packet for G's signed approval (and G's switch).

- **File checks.** Schema `records-analysis-packet-v2`, the `key` recomputed from the body and equal, the file name carrying `key[:12]`; otherwise `IMPORT_INVALID`, exit 1, nothing from that file proposed.
- **Packet checks (before any write).** `packet.agency_key` equals the file `agency_id` and `kind` is `finding` (`IMPORT_IDENTITY_MISMATCH`); each `packet.documents[i]` matches `provenance.documents[i]`; the live project's
  `run-outputs/<run_id>/outcomes/received-items.json` (read-only) has an item with that `original_sha256` and the packet's agency (`IMPORT_DOCUMENT_UNKNOWN`) whose `received_at[:10]` equals `date_received` (`IMPORT_DATE_MISMATCH`, also for a null time). The host's claims are never trusted.
- **Cited pages (DF2007-04).** Every citation written as `record <12 hex> page <n> (<fact id>)` must name exactly one of the packet's documents by its first 12 hex digits and a page from 1 to that record's page count, otherwise the
  packet is receipted `PACKET_PAGE_OUT_OF_RANGE` and nothing is proposed (a malformed `record …` citation, an unknown or ambiguous prefix and an unknown count are refused the same way). The count is never taken from the file:
  it is the number of distinct usable pages of the record's current extraction in `processing-v1/ledger.sqlite`, read through a read-only snapshot and only when those pages run 1..N without a gap; a missing ledger, failed
  or missing extraction, unreadable or symlinked evidence leaves it unknown. Other (legal) citations are opaque. A busy ledger ends the run with `ledger_busy`, exit 75, no receipt, retry later.
- **Receipt.** `<P>/analysis-packets-imported.jsonl` (0600, append-only), one `{key, source, result}` line per packet; result is `proposed r<rev>`, `duplicate`, `IMPORT_*`, `PACKET_PAGE_OUT_OF_RANGE` or `REFUSED <PacketError code>`. A `(key, source)` already there prints `ALREADY` and is skipped, so a re-sent file is a no-op and a refused packet waits for a new key.
- **Output and exit.** Codes and counts only. Exit 0 when every file parsed (refusals are outcomes), 1 on `IMPORT_INVALID`, 75 on `journal_busy` or `ledger_busy` (no receipt, retry later). DFGL-20s moves an outbox file to `packet-outbox/sent/` only after exit 0.
