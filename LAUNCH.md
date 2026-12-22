# Launch guide

How to run the DeFlock Campaign Tool today, what each path delivers, and what has to be true
before the project calls itself launched. Status as of 2026-09-30 (historical; current status: docs/STATUS.md): everything below runs
offline with synthetic data and passing tests; no Worker, runner or campaign built from this
engine has been deployed to a real account yet. The SLO pilot still runs its own private code.

## What exists

| Path | What an organizer gets | Verified by |
| --- | --- | --- |
| Offline CLI (`python3 -m campaign_tool`) | `init` → `kit` (county or city → selected agencies, one drafted CPRA request per law-enforcement agency, governing bodies, law summary) → `build --check` (multi-page site with agency cards, map, findings, sources, meetings, Atom feed, strict CSP) → `backup`/`verify`/`restore` | 411 unittest cases, 18 node tests, CI on Python 3.11–3.13 |
| California law package (`jurisdictions/us-ca`) | CPRA deadlines (10 days + 14-day extension), Civ. Code §§ 1798.90.5–.55, Veh. Code § 2413, SB 54, AG bulletin 2023-DLE-06; 8 rules verified against leginfo text, 1 marked likely, 10 marked needs_attorney_review (author labels, not a review; `python3 -m campaign_tool law review-packet` builds the reviewer packet); status `draft` until a second reviewer signs | `tests/test_law.py`, `tests/test_law_review_packet.py`, `docs/LAW-PACKAGES.md` |
| Agency seed (`data/agencies/us-ca.json`) | 58 counties, 1,043 agencies (sheriff, board, DA, CHP per county; 329 police departments; 482 city councils). Custodian emails, portals and transparency slugs are `null` until an organizer verifies them | `tests/test_discovery.py` |
| Wizard Worker (`workers/wizard`) | Seven screens: location → campaign → agencies → requests → accounts → deploy (plan, apply with per-resource receipts and rollback list) → handoff. Encrypted 1-hour session; no token kept after handoff | 13 vitest cases incl. a full DRY_RUN flow |
| Workspace Worker (`workers/workspace`) | Access-protected organizer app: dashboard, requests with statutory clocks, inbox, records, findings with two-reviewer three-role gate, approvals (every external effect is a card), publish and corrections, subscribers (counts only), meetings and comment kits, settings. Runner API, cron (`0 7,13 * * *` and `30 20 * * *`, evaluated in UTC by Cloudflare: 00:00/06:00/13:30 Pacific until the wizard writes a local-time schedule), inbound mail handler, export.json | 40 vitest cases |
| Public-site Worker | Serves the versioned static site from the public bucket with the site's `_headers` CSP | 3 vitest cases |
| Runner (`runner/`) | Container that leases jobs and runs the engine: classify mail, store attachments by hash, sandboxed extraction, redaction, deterministic detectors, optional model over redacted text only, follow-up drafts, site builds. `strict_local` tier refuses non-local model hosts | `tests/runner/*`, end-to-end pipeline test |
| Outbox (`campaign_tool/outbox.py`) | The only code that sends records requests: journal with idempotency keys, organizer approval and identity required, per-agency daily cap, fee cap, MuckRock 402 → blocked, ambiguous failures block resends. (Newsletters go through the `send_newsletter` executor and Brevo, under an approval card; an ambiguous send there fails the card with the Brevo campaign id and must be checked at Brevo before a new draft is proposed) | `tests/test_outbox.py`, `workers/workspace/test/executors.test.ts` |

## Try it in ten minutes (no accounts)

Guided alternative after cloning: `python3 -m campaign_tool setup --directory ../my-campaign` runs init → offline kit → build → doctor and lists drafts for review; nothing is sent or published.

```sh
git clone https://github.com/Grahammmm/DeFlock-Campaign-Tool.git && cd DeFlock-Campaign-Tool
python3 -m campaign_tool init --directory ../my-campaign --county "San Luis Obispo" --state CA --name "My Campaign"
python3 -m campaign_tool kit --directory ../my-campaign        # agencies + drafted requests, nothing sent
python3 -m campaign_tool doctor --directory ../my-campaign
python3 -m campaign_tool build --directory ../my-campaign --check
python3 -m http.server 8080 --bind 127.0.0.1 --directory ../my-campaign/public
python3 -B -m runner --once --fake                                # exit 3 = idle, pipeline wired
```

Edit `../my-campaign/kit/agencies.json` to untick agencies; re-run `kit` and your edits persist.
`doctor --directory ../my-campaign --stale-days 90` adds `stale_inputs`: the meetings scan, map snapshot, agency
seed and law package sources dated more than 90 days ago, each with its refresh command. Undated inputs are
`unknown` and missing ones `absent`, never assumed fresh. A date after today is `future` (whatever the number of
days): it shows a negative `age_days` and a refresh text that begins "Check the source date and local clock; then",
because a wrong clock or a mistyped date is the likely cause. The generic "Refresh stale inputs" action and the
readiness `stale_inputs` count include these date anomalies. A `future` row is not a legal conclusion. It only
reads; nothing is refreshed.
With `--stale-days`, `stale_inputs` also names each dated object in the public `content/agencies.json` (never the
private `kit/agencies.json`) as `content/agencies.json:<agency_id>.<field>`: `alpr_policy`, `contract`,
`policy_check`, `contract_check`, `pre_implementation_meeting`, `sharing`, each `funding[i]` and only the newest
`transparency[i]` snapshot (zero-based stored index). Stale means `checked_on` is strictly more than N days before
today (exactly N is fresh); a later date is `future`; a present object without a valid `checked_on` is `unknown`.
An unreadable or malformed file is one `unknown` entry named `content/agencies.json`. The refresh is always
"recheck the source and update checked_on", done by an organizer; nothing is fetched or changed. Readiness counts
these entries inside `stale_inputs` and still lists none of them.
Each `reports[i]` check in a profile is named the same way (`content/agencies.json:<agency_id>.reports[i]`, aged by
its `checked_on`, not by the period it covers or `published_on`). Three more public files are aged the same way when
they exist, each row by its own `checked_on` and named by stored zero-based position: every official in
`content/officials.json` as `content/officials.json:bodies[B].officials[I]` ("re-check the official's page and update
checked_on"; build refuses an official checked more than 365 days ago), every schedule in
`content/body-schedules.json` as `content/body-schedules.json:schedules[I]` ("re-check the body's calendar page and
update checked_on") and every `public_copy` check in `content/sources.json` as `content/sources.json:[I].public_copy`
("re-download the public copy and run sources verify-copy"). A missing file adds nothing; an unreadable or malformed
one is a single `unknown` entry named after the file. Historical records (agency actions, statements, coverage and
elsewhere decisions) are left out on purpose: they describe what happened on a date, not a present fact to re-check.
Add `content/` (see `docs/SITE-CONTENT.md` and `examples/fictional-campaign/content/`) to turn
the starter into a real site.
`python3 -m campaign_tool content init --directory ../my-campaign` writes a minimal valid `content/`
with `[EDIT ME: ...]` placeholders to start from (it refuses an existing `content/`).

**Daily use:** `python3 -m campaign_tool today --directory ../my-campaign [--as-of YYYY-MM-DD] [--json]` prints one
ranked to-do list: written-comment deadlines in the next 7 days, past-due and due-today hand-sent requests, findings
ready or blocked, stale comment kits and contacts checked over 180 days ago, each with the command to run. A broken
input file becomes its own "fix <file>" item. It only reads; nothing is sent, filed or published. For the whole records-request routine in order (choose agencies, send by hand, record responses, follow up), see the [records-request organizer guide](docs/REQUESTS-GUIDE.md).

## Hosted path (what the wizard does)

1. Organizer opens the wizard, enters a county or city, confirms the agency list and request
   drafts, pastes a Cloudflare API token with the ten listed scopes, a mailbox or Email Routing
   choice, Brevo list id, and a model provider or `strict_local`.
2. The wizard shows the plan (D1, two R2 buckets, KV, Queue, two Worker uploads, migrations,
   seed rows, DNS, Access app and policy, Email Routing rule, secrets, cron) and applies it in
   the organizer's account, writing a receipt per resource.
3. Handoff shows the workspace URL, the public site URL and the runner token once. The
   organizer starts the runner (Cloudflare Container, a VPS, or their own machine) with
   `WORKSPACE_URL` and `RUNNER_TOKEN`.
4. From then on the cron creates jobs, the runner proposes, the organizer approves in the
   workspace, and the outbox sends.

To stand up the wizard itself: `cd workers && npm ci && npm run check`, copy
`wizard/dev.vars.example` to `wizard/.dev.vars`, set `SESSION_KEY`, and `npx wrangler dev`
(then `wrangler deploy` to the project's own account when ready). Run the first real apply
with `DRY_RUN=1` and read the recorded plan before running it live.

## Gates before "launched"

| Gate | Status | What closes it |
| --- | --- | --- |
| Kit demo for three CA counties | Passed offline (SLO, Monterey, Santa Barbara resolve and draft) | — |
| Fresh account live in under one hour | Not run | Deploy the wizard, run apply against a throwaway Cloudflare account and domain, record timing and cost in this file |
| SLO cut over to the engine | Not started | Export the pilot's originals and ledger; write the import into D1 and R2 (`backup restore` extracts to a local directory and `export_hosted` only exports from a hosted workspace — a hosted restore is not written, see docs/BACKUP.md "Not done"); point the records mailbox at the workspace; retire the old exporter after one clean week |
| Second organizer live, owner's in-chat review passed | Not started | Recruit from the DeFlock victories list or Rural Privacy Coalition; product review is the owner's in-chat review, not an independent security review (ROADMAP item 15 still open). Records items get the automated challenge pass described in docs/CONTRACTS.md |
| Law package `reviewed` | `draft` | A second reader checks each rule against the cited primary text and signs `reviewed_by` |

## Known gaps (also listed in README "Planned")

- Worker executors for `send_request` and `send_followup` fail `sender_not_configured` until
  the engine outbox is bound to the `MailSender` port; the outbox works as a CLI today.
- Runner answers `newsletter_draft` and `backup` jobs with `blocked` (no handler yet).
- OCR: the extract step uses local tesseract/pdftoppm per page and records a visual-review
  hold; without the tools an image-only page is held with an alert, never faked.
- The CLI kit selects all discovered agencies by default while the wizard unticks CHP and the
  district attorney; pick one default.
- `locate --online` (Census geocoder) and `tools/refresh_agency_seed_online.py` have not been
  exercised against the live services.
- The Docker image has not been built in CI yet (no daemon in the build sandbox); the
  workflow exists.
- Windows is unsupported for the runner and intake (POSIX-only sandboxing).

## Decisions recorded 2026-09-30

Keep the name DeFlock Campaign Tool; runner default is a Cloudflare Container in the
organizer's account; newsletter provider is Brevo; privacy tier default `redacted_cloud`
(records stay local, only redacted text reaches a model; known names go in the denylist
because regex redaction cannot catch every bare name) with `strict_local` as a switch; SLO
cuts over at the phase 2 gate;
independent review of records items is the automated challenge pass in `records run`
(deterministic source check plus a second model or declared fresh-context run) recorded on
the stage receipt; the owner's `records approve` is the final gate (decision 2026-10-01,
see docs/CONTRACTS.md "Independent review"). No outside human reviewer is required.
