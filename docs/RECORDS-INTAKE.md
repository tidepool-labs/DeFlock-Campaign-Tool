# M0b: portable intake v3.2

## Importing records you already have

Run `python3 -m campaign_tool import-existing --directory ../my-campaign --from ../records --label first-batch`.
Use an initialized campaign and a sibling folder outside it. The source and campaign
directories must be disjoint in both directions: the source may not be the campaign or
inside it, and the campaign may not be inside the source (for example, do not select
`~/work` as the source when the campaign is `~/work/my-campaign`; use `~/work/records`).
An ancestor source is refused even if the campaign subtree is hidden or holds no records
yet, and nothing is written. The tool does not move or exclude anything for you.
The label is 1–40 lowercase letters,
digits or hyphens, starting with a letter or digit. Each top-level subfolder gets a
separate source label; these labels are not verified agency identities.
Original bytes are stored by hash, never parsed or OCR'd. Repeating a batch is safe:
existing objects and source receipts are reused. Hidden entries, links, non-regular
and oversized files are skipped. Ordinary file errors are recorded and processing
continues; a stored-object integrity mismatch stops intake. Exit 3 means errors or a stop.
The JSON summary names a private `private/imports/` receipt listing each attempted
path, outcome and extension-only kind hint. Keep these receipts private; successful
preservation is not substantive review, redaction, publication or authenticity verification.

If the campaign's `private` entry already exists but is a symlink (including a dangling
one), a file or any other non-directory, import-existing refuses before import, even for an
empty source: nothing is read, changed or written. Inspect and fix the campaign layout
manually before retrying; the tool never deletes or moves files for you. This is an early
check of the existing entry, not a guarantee against concurrent changes.

A receipt is written completely under a hidden name in `private/imports/` and then linked
to its final `<stamp>-<label>[-N].json` name without replacing anything, so a completed
receipt name always holds a full document and an earlier receipt is never overwritten.
If a run is interrupted (or the receipt cannot be written) the preserved objects and ledger
rows stay, and an opaque hidden `.receipt-*.tmp` file may remain; it is never read or
removed by later runs and may be deleted by hand. Rerun the same command: it reuses the
preserved bytes (reported as `present`) and writes a new complete receipt, but does not
recreate the interrupted run's original report.

A file whose own name cannot be stored as UTF-8 text (for example a name with an invalid byte) is
reported as a per-file error before its bytes are read or preserved, so no object is left
without a ledger row; other files continue. Rename the file yourself and rerun the batch.

This is the second M0 code-port slice, independent of the gate PR. It brings the
existing intake, preservation, extraction, quarantine and repair implementation
into the public engine. It does not activate a live campaign or scan a corpus.

## Private configuration, never committed

Create the configuration outside the engine checkout. Paths, agency expressions
and exclusions are operator configuration, not instructions derived from records.
Use private output and config directories. No default campaign roots or agencies
are embedded in the engine. A relative configured path is resolved as documented
by `campaign_tool.records.config`; explicit CLI paths are supported as before.

The JSON object has four supported keys: `roots` (array of source directories),
`output` (private intake directory), `agency_patterns` (agency identifier to regex),
and `excluded_path_fragments` (array of excluded relative path fragments).
An absent optional agency overlay leaves documents unassigned. Hints are not
verified custodians or authenticity findings. Unknown config keys are rejected.

```sh
python3 -m campaign_tool.records.intake.folder inventory --config "$RECORDS_CONFIG"
python3 -m campaign_tool.records.intake.folder extract --config "$RECORDS_CONFIG"
python3 -m campaign_tool.records.intake.folder report --config "$RECORDS_CONFIG"
```

`run` here means **filesystem inventory plus extraction**, matching legacy v3.2.
It is not the future scheduled mailbox-to-board `campaign_tool.records run`.
It does not contact IMAP or portals, run OCR/models/detectors, publish, or send mail.
`inventory`/`run` require explicit input roots; all commands require private output.
Root/output configuration is validated before creating intake output.

Parser subprocesses retain the original timeout, memory and archive limits.
The existing isolated interpreter or private parser bundle can be supplied with
`PYTHONPATH`; no dependency is installed automatically. Missing parsers remain
visible extraction failures rather than successful processing. Local OCR is M2
and requires separate installation approval. No original macros, formulas,
embedded binaries or external links are executed.

## Existing data and prior work

The `docs`, `occurrences`, `units`, preservation, history and extraction-attempt
schemas are retained. Content hashes, original occurrence identity construction,
immutable blobs and parser lineage labels are retained. Corrected DOCX locators
are revision-bound as described below; old extraction attempts remain history. Existing
ledgers are not automatically migrated, copied or reprocessed by installing code.
Do not point this candidate at a canonical ledger until the M1 import/backup and
reconciliation step. Prior digests and reviews will be imported separately; an
extraction stage of `complete` is not a completed source or legal review.

Repair and scope-quarantine remain explicit administrative commands on private
outputs, not automatic intake stages. They can change derived material and must
not be run against the live corpus merely to test installation. Use a private
copy and keep receipts. Scope quarantine moves derived copies, not originals.
Agency mail that the ledger has already saved cannot be taken out yet: naming its
message or an attachment refuses with exit 2 (`path_held_by_ledger`, with the
argument position, never the path) and changes nothing. Mail rows of the old
import name no receipt: their paths are not compared, and a note on stderr
counts them. A saved receipt that is changed, incomplete or of an unknown kind
refuses every name (`ledger_mail_unreadable`). The command takes the lock of a
records run, `run.lock` beside the intake folder, and refuses at once while a run
holds it. A refusal leaves no new file, not even that lock.

## Tests and baseline truth

The unchanged host baseline suite ran **20 tests: 18 passed and 2 failed** before
this port. Both failing tests expected DOCX to be unsupported, although the current
v3.2 source already contains a DOCX XML-text handler. The imported tests change
only their module path, that obsolete expected extraction status, and one test
name. The source tests are not edited. The import manifest records exact source
and destination hashes and the declared adaptations.

Supplemental tests cover explicit-root/output safety, private agency routing,
config rejection, archive worker exclusions, report-only behavior and DOCX
part/paragraph locators. A synthetic empty XML document can yield zero paragraphs;
that extraction status is not evidence that its layout or visual content was
reviewed. Embedded media yields a partial disposition for later visual review.

```sh
python3 -B -m unittest discover -v
```

Tests need the existing pinned pypdf/openpyxl parser environment. CI installs
`requirements-records-test.txt` in disposable GitHub runners only, never on the
campaign host. Locally, `python3 tools/check_test_env.py` lists the pins this
Python differs from (read-only). CI also uses [detect-secrets v1.5.0](https://github.com/Yelp/detect-secrets/blob/v1.5.0/README.md)
with credential network verification disabled, and fails on reported candidates.
Secret scanning is heuristic; manual path/content review remains required.

## Subsequent milestones

M0 is not accepted until both gate and intake PRs meet their review checks.
Then M1 imports the ledger and accepted snapshot into a catalog/private board,
M2 adds approved local OCR, M3 adds deterministic detectors, M4 prepares three
reviewed factual drafts, and M5 integrates mail/export ownership and the schedule.
Keep the pending tier/model/low-value decisions unchanged. No timer, host package,
portal permission, outbound send or website publication is authorized by this PR.

## PR10 review corrections

The engine revision is `portable-intake-2`; the preserved source parser lineage
remains `flock-intake-3.2`. Each new digest binds a parser-affecting policy hash.
Archive/mail exclusion changes invalidate only those container digests, not all
finished child text or unrelated files. Missing pre-port policy hashes require
one refreshed container/DOCX extraction; unchanged legacy non-container text is
retained. Agency routing and host/output paths do not invalidate extraction.
DOCX source ordinals count every paragraph, including empty and table paragraphs,
and restart within each XML part. This remains XML text extraction, not rendering.

An extraction reconciles current child edges against a completed child inventory.
Exclusions are disclosed as partial extraction, but exclusion-only results can
establish a complete child inventory for the remaining scope. Other partial or
failed enumeration never proves an unseen child absent. Explicitly excluded old
links are retired even if another member fails. Each retired edge goes to
`edge_history`, with reason and prior parser version; blobs, receipts, extracted
child units and prior attempts remain preserved. Shared children stay active
through another current parent or a directly inventoried original. An inactive
child's retained units are history and are not counted in active coverage.

Configured exclusions match paths relative to an input root or member names,
never a host directory above that root. Both administrative helpers now accept
`--config` and retain agency routing during reports and config during extraction;
the legacy explicit `--output` invocation still works with unassigned routing.

```sh
python3 -m campaign_tool.records.intake.repair_intake --config "$RECORDS_CONFIG"
python3 -m campaign_tool.records.intake.scope_quarantine --config "$RECORDS_CONFIG" "$EXACT_PRIVATE_SOURCE_PATH"
```

The new regression suite uses temporary synthetic originals only and does not
promote extraction to independent review, run a live corpus, or enable a service.

## Narrow provenance-hash scan approvals

The owner approved the two existing import manifests' provenance hashes. The
scan-result checker accepts only `Hex High Entropy String` hits on complete
SHA-256 field lines in those exact manifests. The complete manifest bytes must
match reviewed pins, the scanner's hashed value must match that exact line, and
each referenced engine file must still match its recorded digest. Source hashes
are pinned historical provenance, not claims that predecessor files are present.
Symlinked/missing files, modified manifests, other paths or detector categories,
and added credential fields fail closed. No detector or directory is excluded.
Any later manifest revision requires a separately reviewed pin update. CI still
runs the real scanner with network verification disabled and never prints values.

Reviewed nonsecret approval-pin literals and two synthetic adversarial-test
lines use exact-line `pragma: allowlist secret` annotations. The scanner
continues scanning every other line, including the complete manifests; these
annotations must not be copied to credentials or private data.

## Effective extraction budget revision

`portable-intake-3` adds a separate budget fingerprint to each attempt, including
failures: non-depth resource limits plus remaining ZIP/EML nesting allowance. A
new direct occurrence or changed resource limit retries once without `--retry`;
an unchanged effective budget remains idempotent. Absolute invocation depth is
retained for audit, not used as the identity of an equivalent budget. Legacy
containers with unknown invocation depth refresh once; non-containers reuse
complete recorded effective limits, or refresh once if those are unknown. Prior
blobs, attempts and edges retain the existing preservation/reconciliation rules.
The updated intake manifest pin binds this reviewed engine revision.

The one-shot worker for folder intake and the runner limits CPU time,
individual file size and open file descriptors. The CPU limit rounds the
wall timeout up to a whole second, with a minimum of one. The parent still
enforces the wall timeout. The file limit starts at 128 MiB and allows for
larger configured archive members and native mail streams up to the existing
expansion limits. The combined response limit still applies separately.
The worker sets its soft and hard descriptor limits to at most 1,024, the
[standard service soft limit](https://man7.org/linux/man-pages/man5/systemd-system.conf.5.html).
The worker never raises tighter inherited limits. All three effective
limits appear in the attempt. Only tighter inherited limits add to the
budget fingerprint, so the normal rollout can reuse completed work.
An interrupted process cannot supply new units or child links.

On a complete or partial PDF or workbook extraction the worker records the library
name and version it loaded (`parser` in its digest); a missing or malformed version is
left out. The parent does not import a parser to guess the version. This is an
observation from the worker: verify package pins separately when installing an image.

Both this worker and the separate native format decoder lower their own
soft and hard [Linux process limits](https://man7.org/linux/man-pages/man2/getrlimit.2.html)
(`RLIMIT_NPROC`) to zero before parsing. Linux counts tasks across the real
user ID. A fixed zero prevents the unprivileged decoder from starting any
new process or thread regardless of other jobs. The parent keeps its own
limits and can still launch OCR. The intake digest records `nproc` in
`effective_limits`. This fixed setting leaves the budget fingerprint unchanged.
Use the pinned single-process parsers. Root and certain privileged processes
are exempt from enforcement. These limits do not isolate files or networks.

The native format decoder starts the same way from the library and the
command line. It runs the installed script in isolated Python mode with
the private derived directory as both its working directory and temporary
directory. The parent supplies only `TMPDIR` in the launch environment,
closes inherited descriptors and disconnects standard input. The parent
keeps its OCR configuration and the existing process group timeout.
The decoder uses the same CPU and descriptor policy as folder intake.
The requested wall timeout also bounds CPU seconds. Each native file stays
limited to 64 MiB, including archive members and mail attachments. Any lower
inherited limit still applies. New worker digests report the effective limits
for all three routes, including images and MSG.

Folder intake and the runner now use the same reader for each new response.
Before writing units or registering a child, the parent checks the original
identifier, both artifact hashes and every child’s size and hash. It streams
the checks and reads units from the exact bytes it verified. An incomplete
report or a mismatched file produces a failed attempt with
`worker_output_mismatch`. A missing digest retains `missing_worker_digest`.
Neither failure establishes that an earlier child is absent. The prior
attempt and its files remain in history. Use the existing `--retry` option
after correcting a file problem. Previously completed work needs no replay.

Native extraction now checks the same original identifier, member sizes and
hashes, and artifact hashes before accepting a result. It parses the verified
units once and checks their count. Image and MSG decoders write only a units
file alongside the digest. Other formats also require the text projection.
For image OCR, the parent checks the original and derived identifiers before
storing the verified PDF bytes or starting OCR. A mismatch leaves the new
result blocked with `invalid_or_bounded_parser_output` and no accepted units,
pages or child references. A failed decoder keeps its issue and releases no
early units or children. Prior receipts and review status stay unchanged.

Current main's site shell, map controller and agency cards are preserved. Its
shell CI installs optional records test dependencies only on disposable runners.
No canonical ledger, host packages, schedule or production site is changed.

## Listing ingested receipts

`status --directory D --list` prints each ledger receipt (hash prefix, bytes, source_id, original name,
received_at) from an in-memory copy of the ledger (no `-wal`/`-shm` file is created; a ledger with a journal or
WAL file beside it is refused); `--source-id S`, `--since YYYY-MM-DD` (or an ISO timestamp with
offset) and `--not-in-sources` (ingested but not yet in `content/sources.json`) narrow it. Nothing is written.
Prefixes are 12 chars; give `sources add` more characters if it reports an ambiguous prefix.

The in-memory ledger copy used by listing, source batches and reviewer packets has a 64 MiB physical-file limit, including any trailing bytes. A larger `private/ledger.sqlite` is refused (`private/ledger.sqlite exceeds the 64 MiB snapshot limit`) without modifying the ledger. This bounds the file read, not total process memory or query time.
