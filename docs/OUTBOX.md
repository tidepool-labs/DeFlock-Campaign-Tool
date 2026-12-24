# Transactional outbox

`campaign_tool/outbox.py` is the only code in the engine that may send a records request or
follow-up. It keeps a local SQLite journal with one row per intended send and refuses to run
a transport unless every safeguard passes. An organizer approves, and the outbox executes.

Status: implemented and tested with an SMTP stub on loopback and a scripted MuckRock opener.
It runs on the organizer's own machine. Any later sender must use this journal (same key,
same states, same caps) rather than invent a second sending path.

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
hyphen. It is refused on requests. JSON drafts supply `intent_id` explicitly;
approval is still required before transport.

A new intent never clears an unresolved send for the request or the agency/day
and fee caps. Existing legacy follow-ups with no reliable intent mapping hold
new intent-based sends for that request/scope (`legacy_followup_intent_unresolved`).
No automatic conversion, deletion or re-keying of legacy receipts is performed.
Inspect provider evidence and plan an explicit reviewed migration; changing scope
or intent to evade a hold is not a recovery procedure. A replay of the same new
intent returns its original receipt, and proposing it again returns the stored row.
Distinct later reminders require separate approvals.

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

## Live access

Live SMTP and MuckRock access needs explicit owner approval per AGENTS.md.

## Tests

`tests/test_outbox.py`: journal permissions and key stability, SMTP stub receives exactly one
message and a second `send` is a no-op, per-agency daily cap (shared by follow-ups), fee cap,
MuckRock 402 → `blocked` and a successful filing, MuckRock 5xx and transport crashes stay
`sending` until reconciled, 401 → `failed`, `In-Reply-To` threading, approval and reconcile
require an identity, CLI round trip.

## Explicit approval after a definite failure

`approve-retry KEY --signature FILE` (`Outbox.approve_retry`) takes an owner signature over
`payload KEY`, which prints the next approval round for a definitely failed row
([APPROVALS.md](APPROVALS.md)). It is for an unchanged draft after a definite failure. Approval must be strictly later
than the failure; merely replaying or refreshing the old envelope is refused.
The row must be failed without a sending/sent timestamp or provider receipt.
Approval history and failure/resolver evidence are appended to the private
`outbox_retry_approval` table atomically with the state change. This method does
not send, lift agency/fee caps or reconcile uncertainty. An independently verified
not-delivered reconciliation needs a subsequent fresh approval. Do not alter the
canonical key or request scope to escape an unresolved effect. The CLI's ordinary
`approve` remains proposed-only; no approval, first or retry, accepts a typed name.

## Records console

An approved letter goes to the Drafts folder and G sends it from there himself. The console also has a button, **Send this
letter**, which is **switched off**: without the file `DECISIONS_DIR/SEND-ON` no page shows it and no tap is taken; only a
letter that already waits can still be cancelled. It does not use this outbox. Only G decides that it is switched on (deploy/records-runtime/README.md, "Sender of
approved letters").

How it works when the file says `live`, or `test` for a letter to the test address only:

1. On `/review` or `/approve` G taps "Send this letter". The tap is his approval too. The console writes one line, `letter_send`,
   into the decision journal; the web process sends nothing.
2. The letter's page says when it goes out, 30 minutes later, with Cancel. A timer on the host looks every minute
   (`letter_send.py`) and hands the letter over when it is due, up to 60 minutes after the tap. Cancel works until then.
3. "Turn down", an edit or "Approve only" from a page opened before the tap cancels the letter and says so.
4. The same page then says what became of it: sent, not sent and why, or that we cannot tell. One function,
   `letter_send.views`, gives every page the state, the words and the buttons. A letter that went out, or may have, is never
   offered again. At most 10 letters go out in 24 hours.

Two ways for an operator to stop a letter that waits:

- One letter: `records approvals edit` with the same text. The new revision is not the one G tapped, so it is not sent. `records
  approvals reject` does not stop it after the first minute, because the sender has approved it by then.
- All letters: remove `DECISIONS_DIR/SEND-ON`. If the file comes back within the 60 minutes, a letter that waits goes out.

An earlier send path of the console used this outbox; it is gone. Its attempts stay in `approvals/mail-send.jsonl`, where the
button's hand-overs are written too. A row that the earlier path left in `sending` is settled with `reconcile`, as above.
