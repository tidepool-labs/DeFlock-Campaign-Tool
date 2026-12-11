# Transactional outbox

`campaign_tool/outbox.py` is the only code in the engine that may send a records request or
follow-up. It keeps a local SQLite journal with one row per intended send and refuses to run
a transport unless every safeguard passes. The runner never imports it; the runner proposes,
an organizer approves, and the outbox executes.

Status: implemented and tested with an SMTP stub on loopback and a scripted MuckRock opener.
It is the organizer's-own-machine path. The workspace Worker's `send_request` and
`send_followup` executors are still typed interfaces; when they are written they must mirror
this journal row for row (same key, same states, same caps) rather than invent a second
sending path.

## Journal

`outbox.sqlite` lives in a 0700 directory at mode 0600. Columns: `idempotency_key`
(primary key), `kind`, `request_id`, `agency_id`, `scope_version`, `channel`, `draft_json`
(the exact `RequestDraft` that will be sent), `fee_cap_cents`, `state`, `approved_by`,
`approved_at`, `approval_evidence`, `sending_at`, `sent_at`, `provider_receipt`, `error`, `resolved_by`,
timestamps.

Requests/legacy key: `sha256(kind \0 request_id \0 scope_version)`. The same request and scope version is one
row forever, however many times a job retries or an organizer clicks. A new scope version is
a new row.

States: `proposed → approved → sending → sent | failed | blocked`.

Approval is a verified owner signature, never a typed name (DF-2, [APPROVALS.md](APPROVALS.md)):
`approved_by` is the principal from the root-owned trust file, and `send` re-verifies the stored
`approval_evidence` against the current `draft_json`, so a row edited to `approved` never sends.

## Follow-up intent identity

Requests and legacy journal rows retain their original three-field key and JSON
bytes. New follow-ups use a distinct approved `intent_id`, not a changed scope.
The canonical hash appends `\0followup-intent-v1\0intent_id` to the original
identity. Intent is 1–100 ASCII letters, digits, period, underscore, colon or
hyphen. The signed gateway requires it for follow-ups and refuses it on requests.
The hosted approval binds it to the stored card idempotency key, preserving the
runner's due-date identity and reapproval/retry identity. Local JSON drafts may
supply `intent_id` explicitly; approval is still required before transport.

A new intent never clears an unresolved send for the request or the agency/day
and fee caps. Existing legacy follow-ups with no reliable intent mapping hold
new intent-based sends for that request/scope (`legacy_followup_intent_unresolved`).
No automatic conversion, deletion or re-keying of legacy receipts is performed.
Inspect provider evidence and plan an explicit reviewed migration; changing scope
or intent to evade a hold is not a recovery procedure. A replay of the same new
intent returns its original receipt. Changed content on that intent conflicts at
the gateway. Distinct later reminders require separate approval cards.

## Safeguards (`Outbox._check`, enforced on every `send`)

The journal reads, safeguards and approved-to-sending claim run in one SQLite
`BEGIN IMMEDIATE` transaction. This serializes competing keys as well as retries
of one key: neither an agency/day budget nor an unresolved-request hold can be
passed concurrently from stale reads. Refusals roll the transaction back. The
transaction commits before calling SMTP or MuckRock, so network operations do
not hold the database write lock. A database lock timeout occurs before transport
and must not be treated as evidence that a provider delivered anything.

| Check | Result |
| --- | --- |
| Row already `sent` | no-op, the transport is not called |
| Row `sending` (previous attempt unresolved) or another `sending` row for the same request | `Blocked(ambiguous_send_unresolved)` until `reconcile` |
| Row `blocked` | `Blocked(blocked)` with the stored reason |
| Not `approved` or no `approved_by` | `Blocked(not_approved)` |
| `fee_cap_cents` above the campaign cap | `Blocked(fee_cap_exceeded)` |
| Draft fee or stored fee column is not valid integer cents, or the two differ | `Blocked(invalid_fee_cap)` |
| An email or filing already `sent`/`sending` to the same agency this UTC day | `Blocked(daily_agency_cap)`; follow-ups count too |

A `Blocked` raised by the transport itself (MuckRock 402) moves the row to `blocked`. An
`OutboxError` (SMTP refusal, MuckRock 401/403/4xx) moves it to `failed`. Anything ambiguous
(socket error after `DATA`, MuckRock 5xx or a reply without an id, any unexpected exception)
leaves the row in `sending` with the error recorded and raises `AmbiguousFailure`; nothing for
that request sends again until an organizer resolves it with `reconcile <key> delivered|
not_delivered --by <identity>`, which needs the provider's own evidence (mailbox Sent folder,
MuckRock request page).

## Fees are exact integer cents

`fee_cap_cents` is the fee a draft offers; the campaign cap (`Outbox(campaign_fee_cap_cents=...)`,
CLI `--fee-cap-cents`) is the largest fee the organizer accepts. Both are exact integer cents
from `0` to `9223372036854775807` (the SQLite signed INTEGER range). Booleans, floats (including
integral and non-finite ones), strings, null, containers, negative and oversized integers are
refused, never rounded, truncated or parsed as dollars.

- Campaign cap: the default is integer `0` (any fee blocks). Python `None` is the only
  unlimited setting and has no CLI spelling. An invalid cap raises `OutboxError` from
  `Outbox(...)` before any directory, chmod or database effect. The CLI accepts only a
  nonempty ASCII digit string in range (leading zeros allowed); anything else is an ordinary
  usage error (exit 2) that does not echo the supplied value.
- `propose` validates the draft fee before the existing-key lookup and before any insert, so an
  invalid replay of an existing key is refused too. The stored draft JSON and the fee column hold
  the same integer. The CLI prints `{"state": "refused", "reason": "fee_cap_cents must be an
  integer between 0 and 9223372036854775807"}` and exits 2.
- `send` re-checks inside the same `BEGIN IMMEDIATE` transaction, after the signature verifies:
  the signed draft's fee and the fee column must both be valid and equal, else
  `Blocked(invalid_fee_cap)` (CLI: `{"state": "blocked", "reason": "invalid_fee_cap"}`, exit 2),
  even with an unlimited campaign cap. The cap compares the signed draft fee. A refusal changes
  no row, timestamp, receipt, approval evidence or retry history, claims no daily slot and calls
  no transport. Changed signed text without fresh approval remains `not_approved`; already-`sent`
  rows remain no-ops even if their old fee data is malformed.

Journals written before this check may hold a malformed or mismatched fee. They are not migrated,
repaired or rewritten. Do not hand-edit, round or re-key such a row to get past the gate: keep
the evidence and have the correction and a fresh approval reviewed independently.

## Transports

- `send_email(draft, SmtpSettings, smtp_factory=None)`: `smtplib` with STARTTLS unless
  disabled, optional login, a `Message-ID` minted locally and returned as the provider
  receipt, `In-Reply-To`/`References` when the draft carries `in_reply_to`.
- `file_muckrock(draft, token, base_url, opener=None)`: `POST /foia/` on MuckRock API v2 with
  `{"agencies": [id], "title", "requested_docs"}`; the receipt is the created request id and
  URL. The base URL must be HTTPS. The adapter refuses redirects. A redirect leaves
  the filing outcome unresolved until an organizer reconciles it. HTTP 402 is
  `no_credits`. The organizer buys credits or switches the row to email.
  A success reply is accepted only as UTF-8 JSON in one of two shapes: an object whose
  `requests` list has an object first, or a flat request object when `requests` is absent
  (a bad `requests` member is never rescued by a top-level `id`). The `id` must be a positive
  integer or a nonempty ASCII digit string with a nonzero digit; booleans, null, zero,
  negatives, floats and other strings are never coerced. Any other reply (including invalid
  UTF-8, malformed JSON or an empty body) raises `AmbiguousFailure("muckrock reply had no valid
  request id; filing state unknown")` with no response content, the row stays `sending`, and
  nothing sends again until `reconcile`. Such a reply may still have filed a request: check
  the MuckRock request page first, and never bypass the hold by changing scope.

Both take credentials as arguments. The CLI reads them from `OUTBOX_SMTP_PASSWORD` and
`MUCKROCK_TOKEN` (names overridable) at the moment of sending and never stores them.

## CLI

A normal SMTP result with a nonempty refusal map means at least one recipient
was accepted and others were refused ([Python SMTP documentation](https://docs.python.org/3/library/smtplib.html#smtplib.SMTP.sendmail)).
The journal holds that attempt in `sending` for reconciliation; neither retrying
the same key nor proposing another scope for the request may resend it. Inspect
delivery by recipient before resolving the hold. An exception stating that all
recipients were refused remains a definite `failed` attempt with no DATA sent.

```
python3 -m campaign_tool.outbox --journal private/outbox.sqlite propose draft.json
python3 -m campaign_tool.outbox --journal private/outbox.sqlite payload <key> > approve.txt
ssh-keygen -Y sign -f ~/.ssh/deflock_approver -n deflock-approval approve.txt    # the owner, after reading it
python3 -m campaign_tool.outbox --journal private/outbox.sqlite approve <key> --signature approve.txt.sig
python3 -m campaign_tool.outbox --journal private/outbox.sqlite --fee-cap-cents 5000 send <key> --smtp-host smtp.example.org --smtp-user requests@example.org
python3 -m campaign_tool.outbox --journal private/outbox.sqlite reconcile <key> delivered --by organizer@example.org
python3 -m campaign_tool.outbox --journal private/outbox.sqlite list --state sending
```

`send` exits 0 on `sent`, 2 on `blocked` (JSON with the reason), 3 on an ambiguous failure
(JSON with `next: reconcile before any resend`). The draft file holds `RequestDraft` fields:
`request_id`, `agency_id`, `scope_version`, `channel` (`email|muckrock`), `subject`, `body`,
`to`, `from_addr`, `fee_cap_cents`, `kind` (`send_request|send_followup`), `in_reply_to`.

## Relationship to the workspace

The workspace's `external_action` row is the approval; the outbox row is the send. The
runner's `draft_followup` handler proposes a `send_followup` card with the subject, body,
recipient and `in_reply_to`; once an executor exists it will turn the approved card into an
outbox `propose` + `approve` (with `approved_by` from the Access identity) + `send`, and
write the provider receipt back to the card and a `correspondence` row (`direction =
outbound`). Live SMTP, MuckRock and Brevo access, like production deployment, needs explicit
owner approval per AGENTS.md.

## Tests

`tests/test_outbox.py`: journal permissions and key stability, SMTP stub receives exactly one
message and a second `send` is a no-op, per-agency daily cap (shared by follow-ups), fee cap,
MuckRock 402 → `blocked` and a successful filing, MuckRock 5xx and transport crashes stay
`sending` until reconciled, 401 → `failed`, `In-Reply-To` threading, approval and reconcile
require an identity, CLI round trip.

## Explicit approval after a definite failure

The hosted gateway calls `Outbox.approve_retry(key, evidence, approved_at)` with its attested
frame; on an organizer's machine `approve-retry KEY --signature FILE` does the same with an owner
signature over `payload KEY`, which prints the next approval round for a definitely failed row
(docs/APPROVALS.md). Either way it is for an unchanged draft after a definite failure. Approval must be strictly later
than the failure; merely replaying or refreshing the old envelope is refused.
The row must be failed without a sending/sent timestamp or provider receipt.
Approval history and failure/resolver evidence are appended to the private
`outbox_retry_approval` table atomically with the state change. This method does
not send, lift agency/fee caps or reconcile uncertainty. An independently verified
not-delivered reconciliation needs a subsequent fresh approval. Do not alter the
canonical key or request scope to escape an unresolved effect. The CLI's ordinary
`approve` remains proposed-only; no approval, first or retry, accepts a typed name.

## Records console send path (`records mail-send`, ships switched off)

The records console can send **one** already-placed follow-up draft per click, through this outbox and `send_email`
(`campaign_tool/records/mail_send.py`). Merging it sends nothing: `records mail-send init --project DIR ...` writes
`approvals/send.json` with `"enabled": false` **and** creates the kill file `approvals/SEND-STOP`. Nothing in code ever
removes a kill file; turning sending on is a manual act by G (set `enabled` true and delete the kill file). Any of
`approvals/SEND-STOP`, `<project>/modes/RECORDS-SEND-STOP` or the `kill_file` named in `send.json` stops every send;
the console then shows a disabled button with the reason.

Per click, in order: console POST (csrf, loopback) with the fingerprint the page showed; switches; the draft re-read
from the Drafts mailbox read-only (SELECT readonly, SEARCH, FETCH BODY.PEEK) and compared byte for byte with the
placement fingerprint; recipient (the thread's reply address, otherwise typed on the page; an address not on the
thread and not in `agency_addresses` needs a typed confirmation); the daily cap (`daily_cap`, default 5, 1 to 20, per
campaign per campaign-local day (see below), on top of the outbox's one-per-agency-per-UTC-day cap); then
`Outbox.propose`, `Outbox.approve` with G's *outbox* SSH signature over the exact payload shown (a queue signature, a
typed name or an untrusted key is refused) and `Outbox.send`. The kill switch is checked before approval and again
immediately before the send. An edited draft has a new revision and fingerprint, so it needs a new click.
Every attempt, success or refusal, is one row of `approvals/mail-send.jsonl` (actor, UTC time, text fingerprint,
approver, outbox key, message id, stable refusal code); it is the decision and audit record. After a send the draft
stays in Drafts (this unit never writes to the mailbox); the console shows `Sent <time>` instead of the button.
`AmbiguousFailure` leaves the outbox row in `sending`: the console says "delivery unknown", a second click refuses, and
the operator runs `python3 -m campaign_tool.outbox --journal ... reconcile KEY delivered|not_delivered --by NAME`.
There is no CLI send and no bulk send. Social posts and website updates are never sent here.

The console's daily budget counts the campaign's own day: the optional `timezone` key (an IANA zone name) in
`<project>/campaign.json`, read by `campaign_tool/records/campaign_config.py`. A missing file or key keeps
`America/Los_Angeles`. A present but invalid file or zone fails closed with `campaign_timezone_invalid`: Settings shows
sending unavailable and the count unknown, and a click is refused and logged before any mailbox, approval or SMTP step.
Each click re-reads the file under the send lock, so the preview's count is never trusted. Changing the zone re-buckets
existing receipts into the new local days; it does not delete receipts or reset a stored counter. This is the console
budget only: the outbox's own agency/day cap stays on UTC days, and no approval, test-recipient, kill-switch or
signature gate changes. There is no `send.json` override and no all-state legal-compliance claim.
