# Records console approvals

The loopback console is private and review-required. A machine-valid row is not
semantic, legal or privacy acceptance. No approval publishes by itself.

| Kind | Console / action | What Approve does | What it never does | Audit |
| --- | --- | --- | --- | --- |
| Record request (`first-request`) and correspondence follow-ups | Dashboard or next-steps → `/approvals/approve` | Verifies G's detached SSH signature over `approval_payload`, scope `records-draft-review-v1`, bound to revision; marks approved-to-send. When mail-drafts configuration is supplied, places the draft in the Drafts mailbox. | Does not send the message. | `approvals/queue.jsonl`: `approve` with `signed_revision`, project, principal, signature; draft placement journal (`mail_drafts.placements`). |
| Draft approval by phone tap (A6; drafts and message ties) | Journal mode (`--export-root DIR --decisions-dir J`): `/review?id=…` (a tie: after choosing the request) → **Approve with phone** → POST `/approvals/phone-approve` | The page shows the exact approval text, the first 12 hex of its sha256, an envelope built by the server (`phone_approval.envelope`: this id, the payload hash from the pinned export, issue time, expiry 24 h, a fresh nonce), the expiry in Pacific time and the WebAuthn challenge; a static same-origin script (`/phone-approve.js`; that page alone adds `script-src 'self'` to the CSP, nothing inline) asks the phone's passkey (user verification required, 120 s). The POST checks CSRF, the row still pending at the same revision with no edit waiting, the envelope's shape, that it names this row and the exported payload hash, its validity window and that its nonce is not already journaled, then journals `phone_approve` (value: the canonical JSON tap; `choice` for a tie). `decisions-apply` verifies it (see `docs/APPROVALS.md`). | The console verifies no signature and writes nothing in the export or the live project; a refusal (400/403/409/503) journals nothing. Does not send, publish or place a mail draft. The typed signature form beside it is unchanged and stays the fallback. | Console journal `phone_approve` entry; `decisions-applied.jsonl` receipt (`APPLIED`, `SIGNATURE_REFUSED`, `REFUSED phone_expired`, `REFUSED phone_replay`); `approvals/queue.jsonl` `approve` with the phone envelope. |
| Sending an approved draft | `/send` → POST `/send` | Re-reads identical mailbox bytes, checks switches, kill files, test-recipient restriction and caps; verifies a separate outbox signature over the exact outgoing text including To; then sends via SMTP. | Draft approval alone is not send approval. Test mode is the default: only `test_recipient` may receive mail until G alone sets `live: true` in owner-only `approvals/send.json`; no console or CLI live switch exists. | `approvals/mail-send.jsonl`: `attempt`, then `sent`/`refused` with actor, time, fingerprint, outbox key and message id; outbox SQLite sent row. |
| Tie a received message to a request (`message_link`) | `/review?id=…` → pick one candidate → `/approvals/approve`, or `records decisions-apply` | Verifies G's detached SSH signature over `approval_payload(choice=…)`, scope `records-draft-review-v1`. For this kind the signed text carries one extra line right after `request:`, `choice: <request_id> (agency <agency_id>)`, built only by `approval_queue.message_link_choice_line` from the candidate `unmatched.choose` resolves. The console shows that exact text for the selected candidate before signing (nothing signable is shown before a selection); `approval_queue payload|approve --choice REQUEST_ID` does the same on the command line. Direct approve and `decisions-apply` rebuild the text from the entry's `choice` and append the link (used from the next run) only when the signature verifies for that choice. | Does not send, publish or place a mail draft. A signature for one candidate never links another: a different `choice` is refused (`SIGNATURE_REFUSED`, HTTP 403) and `message-links.jsonl` is not touched. Old tie approvals signed over the unbound text are unverified and cannot authorize any link; existing link lines are not removed. | `approvals/queue.jsonl`: `approve` with `signed_revision`, project, principal, signature and the bound `choice`; the verified row reports `approved_choice`; `message-links.jsonl` line; `decisions-applied.jsonl` receipt. |
| Tie received messages on G's batch approval (`delegated_tie_batch`, AGE-2432) | No console route; the owner journals ONE `delegated_tie_batch` entry for a batch G approved in one message (`target_id`: sha256 of the value; value: canonical JSON `{reference: "ISSUE-n#<comment uuid>", items: [{id, item_id, revision, choice}]}`), then `records decisions-apply` | `approval_queue.delegate_ties`, all or nothing: each item must still be a pending, never-approved first tie (not a replacement) at its batch revision and message, its choice one of the row's own choices (`unmatched.choose`), and no other request linked to the message. Per item it appends the link first, then an `approve` event with an empty signature and `delegation` {reference, batch_sha256}. The batch must be exactly the one pinned for its reference in `approval_queue.APPROVED_TIE_BATCHES` (reference -> batch sha256, added only by an independently reviewed change after checking the batch against G's approval and the export; never removed); any other item, choice or revision is refused before anything is written (`REFUSED delegation_unapproved`), and the queue reads a delegated approval as approved only while its batch is pinned. An exact replay files nothing. No per-item signature (G 12-09: "filing matches doesn't need my signature"). | Never approves a draft, letter, packet, line or send (`INVALID_TRANSITION`). Never replaces an existing link (corrections stay signed). Any changed item refuses the whole batch and writes nothing. | `approvals/queue.jsonl` `approve` with `delegation`; the row reports `approval_evidence` {revision, project, delegation, batch_sha256} and `approved_choice`; `message-links.jsonl` line with the actor; `decisions-applied.jsonl` receipt. **Rollback:** an engine without this change reads those events as unverified approvals (row pending with `approval_unverified`, queue readable, link lines kept); switching forward again shows them approved. A wrong tie is corrected with the signed relink below. |
| Approve G's chat-approved letters for the Drafts folder (AGE-746) | No console route; the owner runs `records approvals delegate-drafts --project P --reference ISSUE-n#<comment uuid> --actor A`, then `records mail-drafts place` | `approval_queue.delegate_drafts`, all or nothing: every approval payload digest pinned for the reference in `approval_queue.APPROVED_DRAFTS` (reference -> sha256 of the exact bytes G's signature would sign: project, queue id, revision, agency, request, item, kind, body and evidence with the envelope; added only by an independently reviewed change, never removed) must be exactly one correspondence draft that is still pending and never approved at that revision, or already approved by this reference; any edit, rejection, missing or duplicate row refuses everything (`stale_revision`, `delegation_unapproved`) with nothing written. Each approval is an `approve` event with an empty signature and `delegation` {reference, payload_sha256}; the queue re-derives the digest from the row and reads it as approved only while it is pinned. An exact replay approves nothing. (G 12-10: "Approve all. You can create drafts in the outbound folder and I'll send when ready".) | Correspondence drafts only. Never sends: `mail_send` still needs G's outbox signature, and Drafts placement is IMAP APPEND only; G sends from the Drafts folder himself. | `approvals/queue.jsonl` `approve` with `delegation`; the row reports `approval_evidence` {signed_revision, project, delegation, payload_sha256}; `mail-drafts.jsonl` placement rows. **Rollback:** an engine without this change reads those events as unverified approvals (row pending with `approval_unverified`, queue readable); a placed Draft stays in the Drafts folder until G sends or deletes it. |
| Next-step drafts (social post, site update, follow-up probe) | `/next-steps` → `/approvals/approve` | Records a signed decision only. An approved `next-site-update` may separately become a `site_update` packet via `public_packets.from_queue`. | Does not post, send or write a site change. | `approvals/queue.jsonl`: `approve`. |
| Public status lines L1–L6 | `/public-updates`: Veto/Undo, OFF, kill; per-line signed approval (DF2007-10, CON-LINE-APPROVE-1) | Veto/Undo, OFF and kill only make things safer. Per-line approval takes G's detached SSH signature over the exact line payload (`records public-updates line-payload --line ID`, scope `public-update-line-v1`: project, line id, revision = SHA-256 of the line's content, and the exact text), pasted into the form or given to `approve-line --line ID --revision REV --signature-file F`. In journal mode the form only journals `public_update_line_approval` ("recorded; pending apply"); `decisions-apply` verifies it through `public_updates.approve_line`. Recording an approval never advances or posts. At the next `advance`, an approved line posts even with auto-post OFF, without the 12-hour wait; it is distinct from the signed global ON (`enable`). | Never enables auto-post, never posts at approval time, and never bypasses the text checks, per-event uniqueness, daily caps, the kill file or a veto: a kill or a veto after the approval wins, and an edited line (new revision) needs a new approval. Posting writes journal state plus the private `public-status-feed.json`, without transport. Trust unavailable defers the approval (no final refusal). | `public-updates.jsonl`: `switch`, `line_approval` (id, revision, principal, signature), `hold`, `post`, `retract`, `refused`, `alert`; console journal entry and `decisions-applied.jsonl` receipt. |
| Update packets (`document`, `summary`, `finding`, `site_update`) | `/packets` → `/packets/approve` or `/packets/reject` | Shows request, source, revision, age, expiry and the exact signature payload. Approve calls `public_packets.approve`, scope `public-packet-v1`, retaining G's revision-bound signature, 14-day expiry and lint. Reject calls `public_packets.decide`, recording the console actor and private reason. Stale forms conflict. | Never calls `write_change`, enables the packets switch or publishes. CLI write remains separate and requires switch ON plus re-verification. | `public-packets.jsonl`: `approved` with id, revision, principal, signature; `rejected` with id, revision, actor, reason. A later CLI write records `written` with file and SHA-256. |
| Agency page publishing | Read-only `/site-prs` snapshot (DF2007-09, CON-SITEPR-1); no approval action | Page units open draft site PRs held for G's approval. GitHub PR approval and the existing exact-head CI/review merge gates govern publication. The console lists the operator-captured open drafts and their age only. | No console approval, merge or refresh exists; the console never contacts GitHub. | GitHub review record and merge commit. |
| Document redactions | Console takes the pasted signature (DF2007-08, CON-REDACT-1); the CLI verifies it | `records panel --flock-store STORE` lists unsigned proposals at `/redactions` with the exact `flock_redact payload` text and journals a pasted signature (`redaction_signoff`); `tools/flock_redact.py signoff-apply STORE SLUG SHA DOCUMENT --decisions J` replays it through the one `signoff` function, scope `flock-redaction`, same trust file. The console verifies nothing and signs nothing; the separate `apply` still builds the derivative by hand. | Packet approval does not sign off redactions or apply them. A submitted signature is not a sign-off until `signoff-apply` receipts APPLIED. | `<store>/agencies/<slug>/redaction/<sha>/SIGNOFF.json`, then `ELIGIBILITY.json`. |
| Analysis findings | `records finding-review list\|approve\|reject`, or the console's `/findings/review` (journaled; applied at the next analysis tick) | Verifies a detached SSH signature over the exact finding text (`finding_payload`, scope `finding-review-v1`, bound to agency slug, finding id and a sha256 of topic, claim, fact ids and rule ids), or records a rejection with a private reason. The packet step then stops holding that exact finding as `FINDING_UNREVIEWED`. | Does not approve, sign, stage-publish or send the finding packet: packet approval (`public-packet-v1`) stays a separate decision. A changed claim or fact list needs a new review. Trust unavailable is `FINDING_REVIEW_DEFERRED`, never a final refusal. | `<analysis root>/.analysis/finding-reviews.jsonl`: append-only, hash-chained `approve` (principal, signature, finding text) and `reject` (reason). |

## Agency correspondence

Open **Past requests** (`/asks`) and the campaign's private `SOURCE-OF-TRUTH.md`. Read every
thread for the office, including other dockets and attachments already indexed.
Record the specific question and remaining gap in the [private brief](#private-drafting-brief).
Expand an item to see its wording; its request and filing references sit in that item's closed
**Technical details** box. On a phone, **Read past
requests and replies** jumps from the draft to this office's history. Open
**Review details** (closed by default) to see the exact decision and review reference. Each item
lists, in plain words, what was said at public meetings that the question checks: the record (minutes,
staff report, slides or meeting recording), its date, the page, slide or time, and whether our records
back it up, say otherwise or do not back it up. A recorded search with no qualifying claim reads
"we found no clear claim about this in the meetings we checked", never "nothing was said". **Ready
for your review** means a person can now decide whether to approve the draft.
Keep the [request](#new-request) neutral.
Use the [follow-up](#targeted-follow-up) only
for a cited earlier item with a genuine remaining gap.

Run these locally, first before drafting and then with the exact saved draft.
The first command gives the source time, coverage gaps, questions and citations.
The second adds overlap candidates and the digest (`basis`) for the reviewer.
Use one number per line. Cite an earlier unnumbered letter by its message
ID. The matcher compares these letters as well as numbered items and
ignores quoted replies. Neither command approves, places, sends or calls a model.

When the project has a mail sync receipt or a draft evidence directory, new
letter imports, queued first requests, replies, reminders and follow-ups load
the office history and strategy before drafting or intake. Gaps hold the
affected office. For a connected first request, use the exact office name and
both window dates. The drafter selects only items that match an open question
and have no match in earlier asks, answer subjects or held records. This includes
earlier asks with an unknown outcome. The selection uses the same word matching
as the review packet. It can miss a paraphrase or flag an unrelated record.

Fixed replies and playbook letters stay out of the queue if any item fails
that check. A clock reminder also needs a matching original date and a wholly
pending request with no matching records in hand. Check the ledger and write
a more specific follow-up when an overlap needs an explanation. Existing
drafts remain readable and editable. Standalone templates still work offline.
Approval always requires current evidence and independent review.

**First contact.** Check every request and alias for the office. If the
reconciled history has no letters, use [the first letter](#new-request).
Use one verified records desk and a new thread. The default log period is
seven consecutive complete days within the 31 days before the Pacific date
of the mailbox check. For the second item, use the office's applicable review cycle or the
preceding year if the cycle is unknown. Give both items inclusive dates.
Save questions about a particular sharing entry or a narrower set of
administrative fields for a follow-up.

In this case `first-request --queue` prints a private preview and returns
1 without writing a draft. Check the official source for the desk and use
`draft-import` for the finished letter. Supply one address, a null
`thread_item_id` and a checked custodian `recipient_basis` with the
source and locator. The reader must verify the desk, dates, redactions
and actual wording against that evidence.

If the default week would duplicate public records, choose the earlier
week on the open log question. For example, add
`[FIRST-CONTACT WEEK 2026-02-02] The newer weeks are already public.`
after the question. Submit the letter through `draft-import`. This allows
only February 2–8 in addition to the usual dates. The log still needs
redaction, and the second item must still ask for a completed review.

If the office holds different records, document why on each affected
open strategy question. For example,
``- `office/site` Which signed agreement covers the site? [FIRST-CONTACT EXCEPTION] This office owns the land. The operator holds the logs.``
In either case the item must match that question and the independent reader must cite its
ID. The check shows the ID. The reason stays on the private strategy page.
An exception cannot waive a hold, a verified desk, complete history or review.

Home and `/approve` list only drafts that have cleared these checks. Use
`/drafts?state=pending` to inspect or edit a blocked draft. When the owner
marks a draft superseded, put a line starting with `- [SUPERSEDED]` followed
by the full draft ID and revision together in backticks (for example,
`<64 lowercase hex digits>@r0`) and the decision reference on the strategy
page. This withholds that exact revision even after a positive review.
It leaves the original history, other replies and the request clock intact.

**Meeting claims.** Before drafting, compare what officials said in each
meeting with the office's records. Add one `- [MEETING]` line per meeting
naming its transcript, minutes, staff report and row count, then one table row
per claim with its question IDs, date, locator, speaker, statement, finding
(`SUPPORTED`, `CONTRADICTED` or `UNSUPPORTED`), evidence and comparison.
A missing or extra row holds the office. Each reviewed item cites the claims
it tests. Keep the claim IDs out of the letter.

When a search of the office's meetings finds no claim on an open question,
record it as one line, for example
``- [NO MEETING CLAIM] `office/question` | Searched Council agendas, minutes and video 2026-01-01 to 2026-12-10 | through 2026-12-10 | reason``.
Name the kind of source searched (agendas, minutes, video, transcripts,
captions, recordings, staff reports or slides) and the dates searched as
`YYYY-MM-DD to YYYY-MM-DD`, ending on the last meeting date covered, then why
nothing qualified, in at least three words. A line that carries a
`[MEETING]` or `[NO MEETING CLAIM]` marker but does not parse (indented, a
different bullet or spelling) holds its office, or the whole page if it names
no office. The item then cites
`office/question` instead of a claim row, in its private citations
(`claim:office/question`, as of the covered date) and in the reader's
receipt. A search dated after the mail check does not count, and a search
for a question that a claim row also tests holds the whole office.

**Plate-reader vendor.** Record each office's vendor once, from records we
hold (its own or another custodian's, such as a payment or permit), for example
``- [VENDOR] `office` motorola-vigilant | Motorola Solutions (Vigilant) | R1 p.3``.
Use `flock`, `motorola-vigilant` (its LEARN service counts too), `axon` or `other`, the name the letter
uses, and held record locators joined by ` + `. An office that changed
systems gets one line per vendor, and a letter may name any of them. If the records do not show
the vendor, write ``- [VENDOR] `office` unknown | - | NO RECORDS`` as its only line.
A letter that describes the cameras or their data must name the recorded
vendor. Naming any other vendor, such as Flock for a Vigilant office, a name
recorded only for another office, or a system outside the list (Verkada,
Genetec, Neology/PIPS, ELSAG, Rekor, OMNIQ, EPIC iO, Thomson Reuters CLEAR LPR) that no `other`
line records for this office, needs
changes and stops `draft-import` with `vendor_mismatch`. Without a valid line
for the office, a letter that describes the system cannot clear.

```sh
python3 -B -m campaign_tool.records.ask_gate --project PROJECT --agency OFFICE
python3 -B -m campaign_tool.records.ask_gate --project PROJECT --agency OFFICE --id DRAFT_ID
```

The normal private export rebuilds `ask-ledger.json` from the pipeline's frozen
`mail-history/SYNC-STATUS.json` and the records custodian's restricted sibling
directory `PROJECT-draft-evidence` (owner only, directory 0700, files 0600).
The console has no mailbox reader. Keep these inputs and exports out of git.

* Stage the reviewed projection of `MESSAGE-INDEX.csv` (folder, uidvalidity,
  uid and sha256), `REQUEST-ANSWERS.csv`, `RECEIVED-FILES.csv` and
  `PAGE-LEDGER.csv`. The required columns are in `ask_ledger.TABLES`.
  A partial index is cross-checked against the complete sync receipt list.
  File and page joins require the same office, request, record, unit and file
  hash. Every numbered page, sheet or other unit must be present once and
  marked read, with facts and a total matching the file inventory.
* In `correspondence.json`, use the export's `source_project_id`, map
  `agencies` from office key to custodian name and list the offices whose
  histories were checked in `covered`. Include a new office with no mail only
  after checking it across requests. Map each message sha256 in `mail` to a
  list of redaction-checked entries with `agency`, `request`, ISO `date`,
  exact `text` and, where known, the answer table's `round`. Use an empty
  list only for confirmed non-case mail. Keep other correspondence with the
  same office, even when it was excluded as a response to a records request.
  Use `"context_only": true` only for a reviewed outgoing non-request such as
  public comment. The letter stays in the thread and review digest. Numbered
  items are always checked. An unresolved digest can name the
  affected offices in `unresolved`. Keep truncated messages there until the
  full redaction-checked text is available. Unclassified arrivals block every office
  until scoped. Missing history, an unsuccessful sync or a future or missing
  cutoff withholds approval. Measure elapsed time from the successful
  mailbox sync. Hold after 26 hours, the [daily poll warning threshold](../deploy/records-runtime/README.md#mail-arrival),
  including the 25-hour fall-back day and one hour of grace. A new records
  export cannot renew the mailbox cutoff.
* Use `submissions` for cited originals missing from Sent (same fields plus
  `cite`, with `"quoted": true` for the agency's verbatim quotation),
  `holdings` for additional reviewed file/page evidence by office (`cite`, `text`)
  and `aliases` to map file request labels to answer IDs by custodian name.
  Map a disposition in `outcomes` by office and ask ID such as `Sent:7#4`
  to a `status` and inbound `cite` on that request. Ambiguity stays unknown.
  If a request spans offices, `custodians` can bind a draft ID to its
  `agency` and the canonical digest of its exact `envelope`. The draft calendar,
  queue order and Home card use that office’s clock. Draft history, its agency
  filter and the receipt after approval retain the same recipient. A mismatched
  envelope leaves the office and deadline unconfirmed. The filing key stays intact.
* Project the current strategy page from the one maintained source. Use a line
  like ``- `office/timing` Which dated register documents actual disposal?``
  for each open question. To pause that question, add `[HOLD]` after the
  question mark on its line. Keep the reason and the condition for resuming
  in the private note. The console lists paused topics separately. A match
  to a held question or a review citing its ID keeps the draft on hold,
  even if another question is open. Once the condition is resolved, update
  the strategy and obtain a review of the new basis. After a reply add a line like
  ``- `office@INBOX:9` Plan received. | Dates unknown. | Seek the register.``
  and update the open questions. Keep those notes out of the letter.

Only the records custodian admits an independent check to `draft-reviews.json`,
keyed by draft ID. Never import reviewer identity from a draft. Use the real
review reference and canonical model and family identifiers. The reviewer must
be a different agent and model from the drafter and from a different model
family than the approving reviewer. The following example uses synthetic values.

```json
{
  "draft-id": {
    "basis": "digest from the local check", "review_ref": "review-17",
    "drafter": {"agent": "writer", "model": "example-one"},
    "reviewer": {"agent": "reader", "model": "example-two", "family": "two"},
    "approver": {"family": "one"}, "verdict": "SEND",
    "asks": [
      {"number": "4", "verdict": "FOLLOW-UP", "prior": "Sent:7#4",
       "reason": "The plan omits actual disposal dates.", "question": "timing",
       "custodian": "Example Office", "record": "disposal register",
       "from": "2025-01-01", "through": "2025-03-31"}
    ]
  }
}
```

Include every number in order. Use `letter` for one unnumbered request.
Use `NEW` only for distinct scope. For a narrower item touching files on
hand, list the matched file/page citations in `held` and quote the exact
limiting phrase from the item in `exclude`. When earlier answer subjects
cover only excluded material, also list their exact IDs in `answers` and
explain the distinction in `reason`. This cannot override an earlier ask.
A match is a prompt for review.
It cannot establish that a record answers a question. FIX or HOLD withholds
approval. SEND only makes a fully checked revision eligible for the existing
human decision. Save wording changes first. An edit, a changed strategy or a
new reply invalidates the earlier basis. Approval application checks again.

### Private drafting brief

Start with `/asks` for the entire agency, then read `SOURCE-OF-TRUTH.md` and
the [local draft check](#agency-correspondence).
After each reply, update the same strategy page with what it settled, what it
opened and the next narrow record or reason to stop. Resolve any delivery failure,
recent reply, open promise or missing history before proceeding.
Mark a paused question with `[HOLD]` after the question mark in the private
strategy. Leave it out of drafts until the recorded condition is resolved.

Check other request numbers and the files and pages already held. Verify the
receiving office from an official source. For each number, name the open
question ID, the practice or contract term being tested, the custodian,
date range and record type. Mark it NEW or cite an earlier ask ID and give
the specific remaining gap for a FOLLOW-UP. Drop broad requests, repeated
questions and items the office cannot answer. Keep the campaign purpose,
internal citations and review fields out of the letter.

Request: [ID and original date]
Last correspondence checked: [time and source]
Promised update: [date or not supplied]
Unresolved category: [exact scope]
Evidence gap: [file/page/sheet/field]
Requested next step: [missing exhibit, native field definition, narrow export,
redaction basis, or rolling production date]

### New request

To: [official records custodian]
Subject: Access logs and completed review for [office and system]

Please provide the following existing records held by [office].

1. The existing redacted access or search-log export for [system] from
   [week start] through [week end]. Please omit plates, images, names,
   usernames, case identifiers, locations and free text. Please identify
   the dates covered by the export.
2. One completed audit report or signed review checklist for the same system
   from [cycle start] through [cycle end]. Please omit personal and case details.

Electronic native formats are preferred where maintained. Please identify
omitted exhibits and any withholding basis. Please advise before incurring
fees beyond [explicit approved cap].

[requester-approved contact details]

### Targeted follow-up

Thank you for the response to [request ID and date]. We have [supplied material].
Please limit this follow-up to [office] and the original scope.

1. For [earlier item number], please provide [precise missing exhibit or record]
   from [start date] through [end date]. A file and page reference will suffice
   if it was included in the release. Otherwise, please identify the disposition.

## Correcting a wrong message tie (`message_link` replacement)

A tie is never edited or deleted. A reply tied to the wrong request is corrected with a second, signed decision:

1. On the agency page (`/agency?agency=…`), the **Which request each email belongs to** section lists each email matched
   to a request by an approved link. **Wrong request** (POST `/message-links/relink`, CSRF-protected, fields `message_sha256`
   and `supersedes`) only queues one new `message_link` decision for that message. It changes no link and approves
   nothing. In a hosted journal the action is the queue-only `message_link_relink` entry; the page then says
   "queued for next apply", not that the tie changed. A read-only export shows no control; an export taken before this
   feature has no tie metadata and asks for a refresh (an empty set is a real, empty set). The ties shown are the ones at
   the export's age.
2. The decision names the line it replaces: its evidence carries `supersedes` (the SHA-256 of the exact current line in
   `message-links.jsonl`, taken over the stored bytes without the terminating LF) and `replaces` (the current request),
   and offers the candidates **without** the current request. With no other candidate only a rejection is possible. The
   decision identity is one per message and replaced line; asking again for the same line returns the same decision, and
   a later correction (after another line) is a fresh decision.
3. Approve exactly as for a first tie: the signed text carries the `choice:` line (`message_link_choice_line`) and the
   evidence, so the signature covers the fingerprint and the candidate list. Direct approve and `decisions-apply` pass only
   the fingerprint inside that signed evidence to `unmatched.append_link(..., supersedes=…)`.
4. `append_link` accepts a different choice for a message only from such a line, and only while the current line is still
   the replaced one; the check, read and append happen under one lock. If the current link changed after the decision was
   queued the replacement is refused with `message_link_stale` (HTTP 409 on the console, `REFUSED message_link_stale` in
   `decisions-apply`) and nothing is appended. If it changes after the approval was recorded, the approval record stays and
   still no link is appended. An exact replay of an applied replacement is a no-op. A queue-only request, an unsigned
   or wrong-choice approval and a tampered fingerprint never move a link.
5. `read_links` keeps the latest valid line per message, so the outputs stage of the **next** daily run reads the new request
   into `received-items.json`; earlier run outputs are not rewritten. Nothing is sent or published, and the earlier link
   line and the message evidence are kept. To refresh the console after a decision, take a new export.

## Site draft PR snapshot (`/site-prs`, CON-SITEPR-1)

The operator captures the site repository's open draft pull requests outside this tool and imports the saved file. The
tool never runs the command and makes no network call:

    gh pr list -R OWNER/REPO --state open --draft --limit 50 --json number,title,isDraft,url,headRefName,updatedAt > capture.json
    records site-prs snapshot --from capture.json --export-root DIR --repository OWNER/REPO

- `--from` is a local regular file (at most 256 KiB), a JSON array of at most 50 rows with exactly the six fields; every
  row must be a draft and its `url` exactly `https://github.com/OWNER/REPO/pull/<number>` for the named repository.
  Control characters are stripped from titles. Anything else (extra field, other host, duplicate number or key) is refused
  and nothing is written. A full 50-row capture may have been cut off by `--limit`: check the repository separately.
- `--export-root DIR` is the existing console export root (the directory holding `current`) in snapshot mode, or the
  project directory in live mode. The file is `DIR/site-prs.json` (mode 0600, with `captured_at`), beside the sealed
  export and never inside it, so the export manifest and pin are unchanged. A re-import replaces the previous snapshot.
- `/site-prs` lists the rows with their age since the captured `updatedAt` (not proof of review inactivity), says
  "captured N hours ago" and shows a stale banner when the capture is more than 24 hours old. Home links the page when
  a snapshot exists. A missing, malformed or oversize file reads "unavailable", never zero. A snapshot is not proof that a
  pull request is still open or that the list is complete. The page has no merge, approve or refresh control.

## Missing work (not implemented here)

- **CON-LINE-APPROVE-1**: implemented (DF2007-10), see the Public status lines row. Missing: nothing.
- **CON-SITEPR-1**: implemented (DF2007-09) as a read-only snapshot, see
  "Site draft PR snapshot" below. Missing: nothing; the console must not merge them.
- **CON-REDACT-1**: implemented (DF2007-08): the console reads proposals awaiting
  sign-off and journals a pasted signature; `flock_redact.py signoff-apply` reuses
  the existing sign-off path (no new approval chain). Missing: nothing for sign-off;
  building the derivative (`apply`) stays an attended CLI step.
- **CON-FIND-1**: the signed finding-review journal and `records finding-review`
  CLI are implemented (see the Analysis findings row). The console takes the
  review too (DF2007-06): `records panel --export-root DIR --run-id auto
  --decisions-dir J --analysis-root ROOT` serves `/findings/review`, which lists
  each finding held `FINDING_UNREVIEWED` (agency, topic, claim, cited facts with
  record prefix and page, the F4 model verdict and the exact `finding-review-v1`
  text). Approve (a pasted detached signature) and Reject (a private reason) only
  append a `finding_review` entry to `J/decisions.jsonl` (`action`
  `finding_approve`/`finding_reject`, `target_id` `agency:finding_id`,
  `revision_seen` the finding's sha256, `value` the analysis-root binding plus the
  signature or reason); success reads "recorded for the next analysis tick", never
  "approved". The entry is applied by `records analysis-tick --root ROOT
  --from-journal J/decisions.jsonl`, before any agency step or packet staging,
  through `finding_review.approve|reject` with the entry id and expected hash, and
  receipted in `ROOT/.analysis/finding-decisions-applied.jsonl` (0600,
  `{entry_id, at, outcome}` only): `APPLIED`, `STALE_FINDING` (the finding changed
  after the page), `SIGNATURE_REFUSED` or `REFUSED <code>`; a receipted entry is
  `ALREADY`. A missing trust anchor or an unavailable review store is `DEFERRED`
  (nothing receipted, tried again next tick); an unreadable receipt file refuses
  the whole pass (`FINDING_APPLY_REFUSED`). An entry for another analysis root is
  left alone. `records decisions-apply` prints `ANALYSIS_TICK_REQUIRED` for these
  entries and never receipts them. The console is read-only to the analysis root;
  the later packet approval (`public-packet-v1`) stays a separate decision.

No real records or production settings are needed for console tests. Approving
packets works with the packets switch OFF; the switch controls the later CLI
site-change write, not the recording of G's signed decision.
