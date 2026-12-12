# Cloudflare Workers: wizard, workspace, public site

See [hosted path status](STATUS.md#hosted-path-deploy-scheduled-nothing-provisioned-g-2026-11-01) for the decision and remaining work.

`workers/` holds the three Workers described in [CONTRACTS.md](CONTRACTS.md) and
[ARCHITECTURE.md](ARCHITECTURE.md). They are TypeScript, share one npm workspace, and are
tested offline with `@cloudflare/vitest-plugin` (workerd, D1, R2 and KV emulated in
process; no account, no network). Nothing in this directory has been deployed to a
production campaign; the pilot's private repository still runs its own code.

| Package | Purpose | Status |
| --- | --- | --- |
| `workers/shared` | Ports of `campaign_tool` pieces the Workers need: `discovery.locate`/`agencies_for`, `kit.render_combined_request`, `review.review_blockers` (+ `content_hash`), identity minting, the site shell. | Implemented; parity fixtures |
| `workers/wizard` | Public setup flow (seven screens), encrypted session, provisioning plan/apply. | Implemented; `DRY_RUN=1` records calls only |
| `workers/workspace` | Access-protected organizer UI + API, runner API, approvals, cron, inbound mail. | Implemented core; sends are interfaces |
| `workers/public-site` | Serves `sites/<version>/` from the public bucket with the site's `_headers` CSP. | Implemented |

## Organizer entry point

G's item-1 decision chose the Workers organizer workspace, not a second local web UI.
After Access sign-in, `/` shows four blocks: Waiting on you, Where every request
stands, Next action, and Everything you can do. Approval counts come only from
proposed external actions; request groups and reminders come from recorded fields.
Closed and denied requests are collapsed, not counted as open. Dates are reminders,
not legal due dates. The law package remains provisional until reviewed.
Each failed source is explicitly NOT CURRENT without hiding the other blocks.
Next actions come verbatim from the private readiness snapshot with timestamp and
age; absent, invalid, wrong-campaign or stale snapshots never supply actions.
`/status` keeps the previous dashboard. All existing organizer screens remain linked.

Optional `SETUP_URL` links to guided setup only when it is a valid HTTPS URL without
embedded credentials. Unset or refused values show `python3 -m campaign_tool setup`
instead. This is navigation only: destination Access/auth and provisioning approvals
still apply. It adds no provisioning, secret, authentication or deployment change.
The README's `init`, `kit`, `doctor`, `build` path remains the offline fallback.
The `flock_*` operator scripts need the operator's private store and are labelled,
not linked as organizer actions. No deployment or new readiness schedule is included.

## Private readiness snapshot (offline emitter; runner-authenticated transport)

`python3 -m campaign_tool readiness --directory ../my-campaign --campaign-id CAMPAIGN_ID --out snapshot.json`
projects one `doctor_report` into `readiness-snapshot-v1`; it does not post or contact anything.
`--campaign-id` overrides the campaign config's `campaign_id`; if neither is present the command
refuses with `readiness_campaign_id_absent`, writing and posting nothing. No ID is derived.
Counts replace private lists (including doctor's truncated-list remainder counts).
Pass `--contact-max-age-days N` (at least 1) and `--stale-days N` (1–3650) to
check contact and input ages using the same thresholds as `doctor`. These checks
are opt-in, as in `doctor`; without the corresponding flag, that count is 0
because the age check was not requested, not a claim that the data is fresh.
Every next-action sentence is checked using `tools/flock_privacy.py`'s shared patterns.
An unsafe sentence refuses the whole snapshot with its index and category, never its text.
Nothing is filtered, redacted or reworded: emitted actions are exactly doctor's sentences.
Over 40 actions or an action over 240 characters also refuses, without truncation or output.

The organizer/runner who invokes the CLI may separately post that JSON to
`POST /api/runner/readiness`, using the existing runner bearer token. There is no automatic
post or new schedule. The route checks every field, campaign ID and the 300-second future
clock allowance before saving `setting` key `readiness_snapshot`. Older timestamps return
409 without replacing it; equal timestamps are accepted. No approval or request state moves.
`readReadiness(repo, now)` returns presence, currentness, reason, actions, counts, timestamp
and age in seconds. Only valid same-campaign snapshots no older than 36 hours are current;
exactly 36 hours is current, one second beyond is stale. Missing/corrupt/wrong-campaign data
never supplies a default action. Consumers must show age alongside the readiness claim.
This is private organizer metadata, not publication or substantive/legal acceptance.

## Commands

```sh
cd workers
npm ci
npm run sync        # copy data/agencies, jurisdictions, schema and CSS into the packages
npm run check       # sync:check + typecheck + tests (builds the Worker bundles first)
```

`npm run sync:check` fails when a generated copy is stale. `scripts/build-workspace-bundle.mjs`
bundles the workspace and public-site Workers with esbuild into
`wizard/src/generated/bundles.ts` (gitignored) so the wizard can upload them.

Local development: copy each package's `dev.vars.example` to `.dev.vars` (gitignored, and
the credential scan forbids tracking it) and run `npx wrangler dev` in the package.
`wrangler.jsonc` files carry no account values; every binding id is `local`.

## Wizard (`workers/wizard`)

Screens: 1 Location (offline resolution against the California seed, same ordering as
`campaign_tool kit`), 2 Campaign (name, tagline, domain, privacy tier, schedule, organizer
email), 3 Agencies (sheriff, police, county board and city council checked by default;
district attorney and CHP not), 4 Requests (one combined draft per selected law-enforcement
agency; channel `email | muckrock | portal_manual`; fee cap), 5 Accounts (Cloudflare token
with the exact minimum scope list, account and zone ids, Zero Trust team; Email Routing or
IMAP/SMTP mailbox; optional Brevo; model provider, which for `strict_local` must be a loopback
or Tailscale URL; neutral cost table), 6 Deploy (plan, then apply), 7 Handoff.

Session state is an AES-GCM blob in KV (`SESSION_KEY`, 64 hex chars) that expires one hour
after creation; the cookie holds only a random id. Account tokens exist only in that blob
until apply succeeds, then the session is rewritten without them; the generated runner token
is shown once on the handoff screen. `launch-receipt.json` lists resource ids and receipts
and never contains a secret.

The plan is an ordered list of Cloudflare API calls with placeholders resolved from earlier
outputs: token and zone verification; D1 database; R2 buckets `<slug>-originals` and
`<slug>-public`; KV namespace; the two Worker scripts (multipart upload of the built
bundles with bindings); D1 migrations and a seed of the campaign, agencies and drafts; DNS
(`AAAA 100::`, proxied) and Worker routes for `<domain>` and `workspace.<domain>`; an Access
application and an allow policy for the organizer email; Email Routing enable + rule for
`requests@<domain>`; Worker secrets; cron triggers. Apply writes one receipt per resource,
stops at the first failure, and returns the rollback list (newest first). The rollback calls
are listed, not executed, unless `rollbackOnFailure` is set by the caller; the wizard UI does
not execute them. Zone verification fails before any create step unless both the public
and workspace hostnames equal the returned zone name or are its dot-delimited subdomains.

The wizard does not create or bind a Cloudflare Queue: jobs use the D1-backed runner
poll loop. It does not upload IMAP/SMTP Worker secrets, because neither the Worker
nor runner consumes them; selecting that mailbox mode does not configure mail
transport. A future adapter needs its own explicit configuration and review.

`DRY_RUN=1` makes the client record every call without sending it and return synthetic ids,
including an assumed matching zone name, so the whole flow can be exercised offline.
A dry run does not validate the real zone or its ownership. Production deployment still requires the owner
approvals in AGENTS.md.

## Workspace (`workers/workspace`)

The wizard seeds the workspace's private `ORGANIZER_EMAILS` setting with the
single organizer address from campaign setup. It records the setting by name
with a redacted value in the plan. The Access policy step also masks its
list of addresses. Existing workspaces need to configure their approved
organizers separately.

To add an organizer, the account owner must include their address in both
the workspace Access policy and the private `ORGANIZER_EMAILS` setting.
Keep the current organizers on both lists. Use a comma between addresses
in the workspace setting. Matching ignores case. Confirm the new organizer
and a current organizer can each open the workspace.

Before a pilot rollout, confirm that a listed organizer can open the home
page and `/api/me` on staging and that a signed-in account outside the list
gets 403. Keep the list private and retain it on a version rollback.

Authentication: every request except `/api/runner/*`, `/dl/*` and `/healthz` must carry a
Cloudflare Access JWT (`Cf-Access-Jwt-Assertion` header or `CF_Authorization` cookie). The
Worker verifies RS256 with WebCrypto against `https://<team>.cloudflareaccess.com/cdn-cgi/access/certs`
(cached one hour, one refresh on an unknown `kid`), checks `iss`, `aud`, `exp` and `nbf`, and
takes the identity from the token's `email` claim. The `Cf-Access-Authenticated-User-Email`
header alone is never trusted. Runner endpoints use `Authorization: Bearer <RUNNER_TOKEN>`
with a constant-time comparison. The runner token reads jobs, originals by hash and the full
D1 export (`/api/runner/export.json`, for the backup job), so it is a whole-database
credential: keep it only in the runner's environment and rotate it from Settings if the
container or its configuration is exposed.

State-changing requests must come from the workspace origin: a POST that carries a
cross-site `Sec-Fetch-Site` or a foreign `Origin` header is refused with 403 before the
identity check, so an attacker page cannot drive an organizer's Access cookie through the
approval routes. Finding authors are always the verified identity of the submitter.

Screens: Dashboard, Requests (+ detail with the correspondence timeline and a "Draft
follow-up" button that enqueues a `draft_followup` job), Inbox (an organizer confirms or corrects a message classification with `POST /inbox/:id/classification`; the reviewer is the Access identity, and a later `classify_mail` result never overwrites a reviewed row), Records (signed ten-minute
download links served by the Worker; the bucket has no public URL), Findings (review gate
computed by the `review_blockers` port; review receipts take the reviewer from the Access
identity), Approvals (Approve / Edit / Reject / Execute; `approved_by` is the Access email),
Publish (`deploy_site` cards, publications, manifest rebuild), Subscribers (counts, newsletter
drafts with Approve & send, send receipts), Meetings (manual add, comment-kit generator),
Settings (non-secret Brevo settings and the test-signup checklist, backup job button, secret
presence only; runner-token rotation shows the new value once and stores its fingerprint).
`GET /api/export.json` streams the D1 export ([BACKUP.md](BACKUP.md)).

Runner API, exactly per CONTRACTS.md: `GET /api/runner/jobs?lease=300` (atomic lease
with a unique `claim_token`, 204 when nothing is runnable; expired leases retry until
`max_attempts`, then become terminal failures with a deduplicated incident),
`POST /api/runner/jobs/:id/renew` and `POST /api/runner/jobs/:id/result` (both require
the issuing claim token), `GET|PUT /api/runner/originals/:sha256`
(PUT verifies the hash before storing), `POST /api/runner/proposals` (idempotent on
`idempotency_key`), `POST /api/runner/correspondence` (deduped on `provider_message_id`),
`POST /api/runner/receipts` (`receipt_id = sha256([source_id, sha256])`),
`PUT /api/runner/site/:version/*path` (stages one public-site file at `sites/<version>/<path>`
in the public bucket after path, extension, size and `x-object-sha256` checks; nothing is
served until a `deploy_site` card flips `site_version`). A `done` result may carry
`outputs.followups`, which the Worker enqueues idempotently (known kinds only, never
`send_request`); a `classify_mail` result's `outputs.correspondence_update` patches only the
classification fields of its correspondence row. Result completion commits these writes
and a replay receipt atomically. An identical result retry receives the original response;
a changed result or an unaccepted stale claim is rejected. See CONTRACTS.md for migration
and expiry behavior.

`scheduled()` writes a `run_receipt` and enqueues `intake`, `digest` and, for requests whose
determination date has passed without a production or denial, `draft_followup`, with
idempotency keys per schedule slot. `email()` stores the raw MIME at `mail/<sha256>` in the
originals bucket, inserts one `correspondence` row per Message-ID and enqueues
`classify_mail`. `POST /api/deploy-site` executes an approved `deploy_site` card, which flips
the `site_version` setting (D1) and the KV key the public-site Worker reads.

Executors (`src/executors/`): every card kind resolves to a deterministic outcome.
`publish_finding` re-checks the review gate and content hash, writes the publication,
enqueues `build_site` with the full content manifest and proposes `deploy_site`
([PUBLICATION.md](PUBLICATION.md)); `deploy_site` flips the served version;
`send_newsletter` creates and sends one Brevo campaign ([NEWSLETTER.md](NEWSLETTER.md));
`send_request` and `send_followup` hand the draft to the `MailSender` port, whose default
`NotConfiguredSender` fails the card with `sender_not_configured`; `post_social` fails with
`not_implemented` and `pay_fee` with `manual_only` (fees are paid by a person and recorded on
the card). Execution is idempotent: an executed card returns its receipt, a failed one records
`<code>: <message>` and an incident. No code path sends without an approved row.

Migrations in `workers/workspace/migrations/` are immutable once applied; an upgrade is a new
numbered file. `0004_meeting_identity.sql` rebuilds `meeting` (SQLite cannot drop `NOT NULL`
in place: new table, copy, drop, rename, in one transaction with foreign keys deferred) so
`starts_at` may be NULL for `date_state = 'unknown'`, and adds the source identity and revision
columns. Every existing row keeps its values with `date_state = 'known'` and `revision = 1`.
Re-running the file by hand fails on its first `ALTER` and rolls back. Identity rule: the
partial unique index `meeting_source_identity (campaign_id, source_url, item_id, revision)`
covers only rows with both `source_url` and `item_id`, so manual meetings never collide and a
polled meeting cannot be filed twice at one revision; revisions are new rows, never updates
([MEETINGS.md](MEETINGS.md)). `workers/schema/d1.sql` holds the same shape for new installs.

## Tests

`npm test` runs, per package: shared (location resolution, agency ordering, default
selection, request draft parity, review parity fixture, ids); workspace (Access JWT
valid/invalid/expired/wrong audience with a generated RSA key, no trust in the email header,
runner token, lease atomicity and requeue, job results, proposal idempotency, originals hash
mismatch, receipts, correspondence dedupe, approvals requiring identity, every executor with
fakes (publish gate refusals, Brevo create+send, not-configured sender, manual-only fee,
idempotent re-execution), the review/propose/correct/withdraw HTTP flow, newsletter draft
proposals, meetings and comment kits, `/api/export.json` and `/api/backup`, inbound mail
dedupe, cron job creation including the monthly newsletter draft); wizard (session encrypt/decrypt/tamper/
expiry, location resolve, default selection, plan lists every resource, DRY_RUN receipts and
rollback, stop on failure with rollback, multipart upload and secret wiring, full HTTP flow
with no token persisted after handoff); public site.

The review parity fixture `tests/fixtures/review-cases.json` is checked by both
`tests/test_review_fixture.py` (Python reference) and `workers/shared/test/review.test.ts`.

## Not done here

Binding the engine-side outbox ([OUTBOX.md](OUTBOX.md)) to the Worker's `MailSender` port, runner
handlers for `newsletter_draft` and `backup` (the runner in `runner/` handles classify, extract,
digest, follow-up drafts and site builds; see [RUNNER.md](RUNNER.md)), social posting, Brevo
webhooks, queue consumers beyond the poll loop, Access group management beyond the organizer
policy, and any production deployment. See [ROADMAP.md](ROADMAP.md).
