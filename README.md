# DeFlock Campaign Tool

Open-source tools to help local organizers investigate automated license plate reader (ALPR) use, preserve public records, publish carefully reviewed findings, and participate in local government.

**Status: early development, not a production-ready campaign platform.** The initial implementation is an offline starter. It does not contact agencies, send email, provision infrastructure, determine legal violations, or publish findings automatically.

## Organizer entry point

If your campaign has a hosted workspace, sign in there: its home screen shows
what is waiting on you, request reminders, snapshot age and every organizer action.
The previous dashboard is at `/status`. [Workers setup and status](docs/WORKERS.md)
explain this interface; this repository does not provision a workspace for you.

## Start locally

This is the documented fallback when a hosted workspace is not available.

New organizer? After cloning, run `python3 -m campaign_tool setup --directory ../my-campaign`.
Answer name, county, two-letter state and optional city/place; setup runs offline and lists drafts to review.
For no prompts, add `--name "Your Campaign" --county "Your County" --state CA --yes`.
Re-run with the same answers to keep existing work. Nothing is sent or published.
The individual commands remain available below.

The portable offline starter below requires Python 3.11 or newer and no third-party
Python packages. Full records intake/extraction has a separate Linux runtime and
parser requirements; see [Records runtime](docs/RECORDS-RUNTIME.md). The starter
running on macOS does not make it a records host: `python3 tools/records_host_check.py
--target RUNTIME_DIR` answers row by row which requirement a machine fails ([host check](docs/RECORDS-CONTAINER-HOST.md#host-preflight)).

```sh
git clone https://github.com/Grahammmm/DeFlock-Campaign-Tool.git
cd DeFlock-Campaign-Tool
python3 -m campaign_tool init --directory ../my-campaign --county "Your County" --state CA --name "Your Campaign"
python3 -m campaign_tool kit --directory ../my-campaign
python3 -m campaign_tool doctor --directory ../my-campaign
python3 -m campaign_tool doctor --directory ../my-campaign --checklist  # [ok]/[todo] rows; each todo names its next step and who takes it
python3 -m campaign_tool build --directory ../my-campaign
python3 -m http.server 8080 --bind 127.0.0.1 --directory ../my-campaign/public
```

`kit` resolves the county (or a city given with `init --location "Morro Bay"`) against the offline California agency seed and writes `../my-campaign/kit/`: an organizer-owned `agencies.json`, one draft records request per sheriff, police and CHP entry, governing bodies, and a law-package summary. Nothing is sent and no agency is asserted to use ALPR; see [docs/AGENCY-DISCOVERY.md](docs/AGENCY-DISCOVERY.md) for what to verify before sending. To take one records request from choosing agencies to a recorded response, follow the [records-request organizer guide](docs/REQUESTS-GUIDE.md). To pass a campaign to a new organizer, follow the task-ordered [handover guide](docs/HANDOVER.md). For what each California request scope asks for and what to check when a response arrives, read the sourced [records primer](docs/RECORDS-PRIMER.md); it is orientation, not legal advice.

Open http://127.0.0.1:8080. The generated site is a neutral campaign starter, not a claim that any agency violated a law. Use an external campaign directory so private records do not live in the software repository. A stopped command prints a `Fix:` line when the cause is known; the [troubleshooting guide](docs/TROUBLESHOOTING.md) explains the refusals organizers meet most often and the next command for each.

## Preserve a document

```sh
python3 -m campaign_tool ingest --directory ../my-campaign --file examples/synthetic-county/policy.txt --source-id demo-production-001
python3 -m campaign_tool ingest --directory ../my-campaign --dir ../production-001 --source-id demo-production-001  # whole folder; per-file stored/present/skipped, no links followed
python3 -m campaign_tool ingest --directory ../my-campaign --dir ../production-001 --source-id demo-production-001 --dry-run  # preview: would_store/present/skipped; writes nothing
python3 -m campaign_tool ingest --directory ../my-campaign --zip ../production-002.zip --source-id demo-production-002  # archive and members by hash, never extracted; --dry-run works too
python3 -m campaign_tool ingest --directory ../my-campaign --eml ../production-003.eml --source-id demo-production-003  # message as is plus each attachment; --dry-run works too
python3 -m campaign_tool status --directory ../my-campaign
python3 -m campaign_tool status --directory ../my-campaign --check
```

`ingest --zip` stores the archive itself, then each regular member read from it in memory (nothing is extracted to disk), each with its own receipt named `archive.zip/member/path` and a ledger `contains` row linking member to archive. Archives over 200 MiB, files that are not a zip archive and archives with more than 2000 entries are refused before anything is written. Members that are not stored are listed by skip code and the archive is still stored: `directory`; `unsafe_name` (absolute, drive-letter, `..`, empty or NUL name, backslashes counted as separators, or a receipt name over 255 characters); `duplicate_name`; `encrypted`; `symlink`; `too_large` (over 50 MiB, read capped at 50 MiB + 1 byte whatever the header claims); `ratio` (more than 100× its compressed size); `unreadable` (corrupt data, CRC or size not matching the header, or an unsupported method). Nested archives (`.zip`, `.7z`, `.tar.gz`, ...) are stored as ordinary members and never opened.

`ingest --eml` stores the `.eml` message byte for byte, then each attachment (the decoded payload of a part with a filename) as its own object with a receipt named `message.eml/<filename>` and a ledger `contains` row linking it to the message. Filenames are reduced to a basename (`/` and `\` both separators) without control characters, NFC, at most 120 characters; an empty, `.` or `..` name becomes `attachment-<n>` and a repeated name gets `-2`, `-3` before its extension. Body text, HTML alternatives and inline parts without a filename stay only inside the stored message; a forwarded `message/rfc822` part is stored as one `.eml` member and never opened. Messages over 50 MiB, malformed MIME (a multipart without a usable boundary) and messages with more than 200 MIME parts are refused before anything is written; an empty attachment is listed as `empty` and one decoding to over 50 MiB as `too_large`. No header value (Subject, From, To, Date, ...) is ever printed.

`ingest --mbox mailbox.mbox` stores the local mbox export itself, then each message exactly as `--eml` stores one, with a receipt named `mailbox.mbox/message-<n>.eml` and a `contains` row linking it to the mailbox (its attachments are `mailbox.mbox/message-<n>.eml/<filename>`, linked to the message). Messages are split in memory at each line beginning `From ` (that line is not stored; `>From ` lines are kept as they are) and nothing is extracted to disk. A symlink, a non-regular file, a mailbox over 200 MiB, a file not starting with `From ` and a mailbox of more than 500 messages are refused before anything is written; an `empty`, `too_large` (over 50 MiB) or `malformed` message is listed by number and the others are still stored. `--dry-run` works too, and no header value is ever printed.

`status --check` re-hashes every file in `private/objects` against the ledger and names missing, altered, orphaned, leftover `.intake-*` or unexpected entries by hash or file name only. It never writes, moves or deletes; exit 3 means problems were found, 0 a clean store.

Original bytes are preserved under their SHA-256 hash. Separate receipt identities record where an identical document was received. Repeating the same source ID and bytes does not duplicate a receipt. A hash establishes byte identity, not authenticity or truth.

## Included in this alpha

- County/state configuration with safe defaults and local setup diagnostics.
- Offline agency discovery for all 58 California counties (`data/agencies/us-ca.json`, unverified seed) and a drafted-request kit.
- Static, mobile-friendly website generation: a neutral starter from `campaign.json` alone, or a multi-page campaign site (findings with hashed sources, agencies, source library, meetings, Atom feed, agency cards and optional MapLibre map) from a reviewed `content/` directory with a generated Content-Security-Policy; see [docs/SITE-CONTENT.md](docs/SITE-CONTENT.md).
- Private local document storage and SQLite receipt ledger.
- A review-gate library binding independent review receipts to finding content; volunteer reviewers follow the role-by-role [review guide](docs/REVIEW-GUIDE.md), and the person writing a finding follows the task-ordered [findings guide](docs/FINDINGS-GUIDE.md); the press, social and newsletter volunteer follows the draft-only [outreach guide](docs/OUTREACH-GUIDE.md); the organizer who follows public meetings follows the task-ordered, offline [meetings guide](docs/MEETINGS-GUIDE.md); the volunteer who researches agency profiles (policy, contract, funding, transparency portal, sharing list, reports, agency actions and archived copies of official sources) follows the task-ordered, offline [profile research guide](docs/PROFILE-GUIDE.md); the volunteer who looks after the camera map follows the task-ordered [camera map guide](docs/MAP-GUIDE.md).
- Synthetic policy, search log, agreement, and agency reply fixtures.
- Offline newsletter drafts (`python3 -m campaign_tool.newsletter`), meeting import for Legistar, CivicClerk, Granicus, AgendaCenter and iCalendar (ICS) agendas with an ALPR keyword filter (`campaign_tool meetings --platform` `legistar`, `civicclerk`, `granicus`, `agendacenter` or `ics`, fixture-driven without `--online`; each platform takes its own options, see [docs/MEETINGS.md](docs/MEETINGS.md)), and verified `backup` / `verify` / `restore` of a campaign directory, with optional GnuPG encryption (`backup --encrypt-to`), a keep-rule report that deletes nothing (`backup-list`) and a restore drill in a temporary copy (`backup-drill`); see [docs/BACKUP.md](docs/BACKUP.md).
- A private records console (`records panel`, loopback only; not installed or started by this repository): Home, request board, agency timeline, documents, calendar and oversight pages, and draft approval that by itself never sends or publishes; sending an approved draft is a separate, opt-in step that is test-only by default. See [docs/RECORDS-ADMIN-PANEL.md](docs/RECORDS-ADMIN-PANEL.md) and the [console approvals matrix](docs/RECORDS-CONSOLE-APPROVALS.md).
- Portable records-analysis and review skills.
- Architecture, implementation roadmap, operator checklists, request templates, and contribution guidance.

An offline test suite (synthetic fixtures only, no network) runs in GitHub Actions on every pull request and push to `main`. Run it locally with `python3 -B -m unittest discover -v`, then `python3 -B tools/check_public_tree.py` and `node scripts/scan-secrets.mjs` before pushing. A passing suite checks structure and safeguards; it is not independent legal, privacy, or capacity validation, and no production-readiness claim is made.

## Jurisdiction law packages

`jurisdictions/us-ca/package.json` encodes California's Public Records Act deadlines and the SB 34 ALPR statute (Civ. Code § 1798.90.5 et seq.) as data, with a primary source and effective date on every rule. It ships with `status: draft`; `doctor` reports `reviewed_law_package: false` until an independent reviewer marks it `reviewed`. Preview a package with `python3 -m campaign_tool.law show us-ca`. See [jurisdictions/README.md](jurisdictions/README.md) and [docs/LAW-PACKAGES.md](docs/LAW-PACKAGES.md).

## Cloudflare Workers (tested offline, not deployed)

Tested offline, deploy scheduled, nothing provisioned: see [hosted path status](docs/STATUS.md#hosted-path-deploy-scheduled-nothing-provisioned-g-2026-11-01).

`workers/` contains the setup wizard, the Access-protected organizer workspace and the public-site Worker described in [docs/WORKERS.md](docs/WORKERS.md): resumable setup with an encrypted one-hour session, a provisioning plan with per-resource receipts and a rollback list (`DRY_RUN=1` records calls without performing them), Access JWT validation, the runner API from [docs/CONTRACTS.md](docs/CONTRACTS.md), approval cards, cron run receipts, inbound-mail preservation, the review and publication workflow ([docs/PUBLICATION.md](docs/PUBLICATION.md)), Brevo newsletter drafts and sends behind approval cards ([docs/NEWSLETTER.md](docs/NEWSLETTER.md)), manual meetings with comment kits ([docs/MEETINGS.md](docs/MEETINGS.md)) and the D1 export and backup job ([docs/BACKUP.md](docs/BACKUP.md)). Run `cd workers && npm ci && npm run check`. No campaign has been deployed with it; `send_request`, `send_followup`, `post_social` and `pay_fee` executors refuse with stable codes until an outbox or a person completes them.

## Runner, digest and outbox (tested offline, not deployed)

Tested offline, deploy scheduled, nothing provisioned: see [hosted path status](docs/STATUS.md#hosted-path-deploy-scheduled-nothing-provisioned-g-2026-11-01).

`runner/` is the container that pulls jobs from the workspace Worker and runs the engine: `classify_mail` (rule-based classification of preserved MIME, attachments stored by hash with receipts), `extract` (the sandboxed intake worker reused unchanged), `digest` (`campaign_tool/digest`: deterministic redaction with stable placeholders, versioned detectors with exact locators, an optional model over redacted text only, `strict_local` refusing non-local model hosts; every conclusion without a model is `needs_attorney_review`), `draft_followup` (proposes a `send_followup` card, never sends) and `build_site` (builds, leak-checks, stages to the public bucket and proposes `deploy_site`). `campaign_tool/outbox.py` is the only code that sends records requests (newsletters go to Brevo through the `send_newsletter` approval card): a journal with idempotent keys, approval and identity requirements, per-agency daily and fee caps, MuckRock 402 → blocked, and ambiguous failures that block resends until reconciled. See [docs/RUNNER.md](docs/RUNNER.md), [docs/OUTBOX.md](docs/OUTBOX.md), `runner/Dockerfile`, `runner/compose.example.yml` and `runner/cloudflare-container.md`. Smoke test: `python3 -B -m runner --once --fake` (exit 3 = idle). No runner has been attached to a deployed workspace and no live send has been made.

## Run the records pipeline

`python3 -m campaign_tool.records run --root ../records-root --inbox ../inbox` preserves every
`.eml` in the inbox and advances each original through extract, catalog, detect, review
(with an independent challenge pass), compare and privacy in one ledger. `records status --root`
prints the counts, blocked items and proposals awaiting the owner. Model calls are optional
(`MODEL_BASE_URL`, `CHALLENGE_MODEL_BASE_URL`) and only ever receive locally redacted text.
Nothing is published or sent by this command. `records approve --root R --proposal ID --owner YOU`
binds your decision to the exact public bytes; `records publish --root R --proposal ID --staging DIR`
copies only approved bytes to a staging directory with versioned releases, and `--rollback`
restores the previous release. There is no live target in the engine. `records reopen --root R
--proposal ID --reason "..."` is the correction path: it reopens review (or an earlier stage with
`--stage`) for that record, clears the approval, and the next `records run` regenerates the public
content for re-approval; `publish` then records a correction against the previous release.
`records status` lists `drifted_proposals` whenever a public file on disk no longer matches the
reviewed hash in the ledger; such a file can never be published.

`records run` holds an exclusive lock on the root (`run.lock`), so a second run on the same
root fails at once with `root_locked` instead of racing for stage leases. Under that lock it
first finalises any run a dead process left open (`interrupted`) and frees that process's
abandoned stage leases, so a crash between a lease and its promotion is recovered on the next
run rather than after a 300-second TTL; both are recorded as keyed alerts. The intake report
separates `preserved` (new occurrences) from `replayed` (bytes and occurrence already held).

`records run --root R --mail-config /path/mail.json` fetches new messages over IMAP before
advancing stages. `mail.json` is an owner-only (0600) file naming `host`, `username`,
`account_id`, optional `folders` and either `password_file` (0600) or `password_env`; the
password never appears in reports, run rows or checkpoints. An existing owner-only
flat JSON credential file can instead be reused through a generic `password_source`
mapping; see [private IMAP configuration](docs/IMAP-CONFIG.md). The global
`max_messages_per_run` defaults to 200 and accepts integers from 1 through 200;
failed fetches and replays consume the same budget across all folders, with
deferred counts reported and deferred UIDs left checkpoint-safe. Messages are fetched with
`BODY.PEEK[]`, so fetching never touches read flags or uses them as state (marking saved mail read is the
separate, opt-in [`mail-seen`](docs/IMAP-CONFIG.md) command). A per-folder
`(uidvalidity, highest_uid)` checkpoint in the ledger advances only past fully preserved
messages; a UIDVALIDITY change re-enumerates the folder and byte identity keeps the replay
free of duplicate originals. Folders the account exposes but the config omits, and configured
folders the server lacks, raise keyed alerts visible in `records status`.

### Seed request candidates from a reviewed tracker

With the records runner stopped, preview the rows to add to an existing private project:

```sh
python3 -m campaign_tool.records requests-import --project PROJECT --tracker MASTER-REQUEST-TRACKER.csv
```

Add `--apply` to insert missing agencies and requests. The CSV must have an `agency`
and `request_id` for each row, with unique request IDs; `submitted` (or `submitted_at`)
and `status` are optional. The request ID becomes the reference used to suggest matches
from mail subjects. Conflicting identities refuse the whole import, including a request ID
the ledger already holds under another agency or spelling
(`tracker_row_N:external_ref_conflict`; fix the tracker's agency name). Existing rows are
never updated; rerunning with the same tracker adds zero rows. The import does not link
mail, refresh pending decisions, or write approvals. The next outputs run can suggest
candidates; each link still needs review.

To seed a campaign that already has registry IDs, use a private reviewed tracker
copy with a `Canonical agency ID` column and pass `--canonical-agency-ids` for
both preview and apply. Every row needs an exact registry slug (lowercase letters,
digits and single hyphens between groups, at most 60 characters). A name and ID
must agree with each other throughout the file and with any existing ledger row;
the importer does not guess aliases or rename agencies. Preview first. The
ledger custodian should back up the stopped ledger before apply and restore that
backup if the readback fails, before resuming the runner.

Add `--portal-hosts` with a `Portal host` column (blank allowed) to record each new
agency's own records-portal host, for example its NextRequest subdomain. A portal
download from exactly that host then offers that agency's requests as link
candidates. The host is set only on agencies the import creates; one that differs
from an existing agency's host, or that another agency holds, refuses the file
(`tracker_row_N:portal_host_conflict`).

## Planned, not yet implemented

The current list of planned work, and of what is live, offline-only or frozen,
is in [docs/STATUS.md](docs/STATUS.md).

See [LAUNCH.md](LAUNCH.md) for the end-to-end picture and the launch gates, plus [roadmap](docs/ROADMAP.md), [architecture](docs/ARCHITECTURE.md), [data handling](docs/DATA-HANDLING.md), and [Cloudflare launch checklist](docs/CLOUDFLARE.md).

## Evidence before conclusions

Downloaded is not analyzed. Extracted is not reviewed. Missing text is not automatically proof of misconduct. Compare conduct with the rule and policy in force on the event date, consider exceptions and counterevidence, and retain exact source locators. AI assistance is not legal advice or a guarantee of accuracy. To read a proposed local surveillance or ALPR ordinance, see the [draft ordinance reading aid](docs/ORDINANCE-CHECKLIST.md): questions tied to enacted code sections, not advice and not an implemented product capability.

## Accounts and costs

The offline starter needs no subscriptions. A live campaign will normally need a domain, hosting account, mailbox, and newsletter provider. AI/OCR, map services, and records fees may add costs. Organizers own their accounts and data. Paid provisioning and external sends require explicit authorization.

## Independence and license

Inspired by practical lessons from DeFlock SLO. No private SLO records, subscribers, secrets or account settings are included. The original page frame and CSS are the first extracted engine components; campaign content and third-party assets remain separate. This is an independent project; no endorsement by the broader DeFlock project is implied. Explore the existing [DeFlock map ecosystem](https://github.com/FoggedLens/deflock) before duplicating map work.

New repository code and documentation are Apache-2.0 licensed. Third-party data, source documents, logos, and map databases retain their own rights.

## Optional records intake port

The filesystem intake v3.2 port and its synthetic tests are documented in
[Records intake](docs/RECORDS-INTAKE.md). Unlike the standard-library starter,
PDF/workbook extraction requires the pinned parser environment. The port is
not an enabled mailbox service, OCR pipeline, or website publisher. Campaign
configuration and every original remain outside this public repository.

## Records pipeline M0a

The reusable records gates and synthetic regression suite are now in the engine.
See [records pipeline implementation status](docs/STATUS.md); the historical [M0a notes](docs/RECORDS-PIPELINE.md) keep commands,
import provenance, limitations, and the original M0b-M5 plan. Run the suite with
`python3 -B -m unittest discover -v`. This tested offline slice does not mean the
complete campaign platform, automatic intake, or a live deployment is ready.

## Engine/campaign split

The next development stage separates a reusable public engine from private campaign configuration and approved public content. See [the staged split plan](docs/SPLIT-PLAN.md). The first extraction is the shared site shell and CSS, with owner approval of original-code rights. See [shell contract and limitations](docs/SITE-SHELL.md) and the [fictional example](examples/fictional-campaign/README.md). Maps, signup, analytics and deployment extraction remain unfinished.
