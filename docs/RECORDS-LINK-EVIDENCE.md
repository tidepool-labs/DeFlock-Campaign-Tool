# Evidence for message-to-request ties (`records link-evidence`)

Some received messages cannot be tied to a request automatically. Each one becomes a "Tie this message to a request"
decision in the console. This command helps the person deciding: it lists, per PENDING tie decision, which requests the
message could answer and why. It is read-only. It links nothing, queues nothing, approves nothing and sends nothing.

```
records link-evidence --project PROJECT --out NEW_FILE.json [--own-domain campaign.example]
```

It reads the approval queue (read-only) and takes every pending tie decision, whatever run queued it. A tie that was
already approved or rejected is never listed. It also reads a read-only snapshot of the ledger; the message date is the
ledger's receipt time, in the same order as the received-items register (earliest valid incoming mail time, else a
unique parent message's mail time, else the earliest occurrence time; UTC day). Run reports are not read, so a re-tie
queued by a later run keeps its date. It writes one new owner-only (0600) JSON file.
The report says whether the request tracker was `read`, `missing` or had `no_contact_column`, and how many
`contact_domains` it gave; a tracker that cannot be read safely is refused (`link_evidence_tracker_invalid`, exit 2,
nothing written).
An existing `--out` file is refused (`out_exists`) and left as it is. A busy ledger or queue is refused with exit 2 and
nothing is written. If the ledger has no valid time for a message, its date is unknown and no request is left out by
date.

## Signals per message

| Signal | Meaning |
|---|---|
| `sender_kind` | `agency_portal`: the sender is under a records-portal host that only one agency uses. `records_portal`: the sender is under a portal host several agencies share, or on a known portal platform (the same vendor list the release-link register uses) that those agencies' hosts are on, so it cannot tell agencies apart. `agency_mail`: the sender is under a mail domain an agency lists in the project's request tracker (`MASTER-REQUEST-TRACKER.csv`, column `agency_contact`, read-only; only `name@domain` addresses count, web links do not; a domain several agencies list is shared by all of them; the closest domain wins). Its candidates are that agency's ledger requests; an agency the ledger does not know yet gives no candidate, and `contact_agencies_not_in_ledger` counts those. A portal host or platform match comes first. `own_mailbox` (a `--own-domain`, which also wins over a tracker contact), `other`, or `unknown` (no sender domain). Domains are never grouped by guessing from the number of labels. |
| `reference` | Not used. The message Subject is not read, so a request reference in it never makes a match (review fallback: complete-reference matching across punctuation and non-ASCII text could not be made safe enough in this slice). |
| dates | A request submitted after the message date is never a candidate (`later_requests_excluded` counts them). |

## Verdict

- `ONE_CANDIDATE`: exactly one request, by the sender and the date. It is one candidate, not a confirmed tie.
- `SEVERAL` or `NONE`.

`basis` is the sender kind (null when there is no candidate). `not_a_response_candidate`
marks messages from `other` or `own_mailbox` senders with no candidate (never an `agency_mail` sender, so a likely
agency reply is never offered for dismissal). `counts.agency_mail` counts the `agency_mail` senders. Each row also names its `decision_id`, the
`source_run_id` that queued it, and `decision` (`tie`, or `re-tie` for a "this tie is wrong" decision; a re-tie never
offers the request it replaces). No verdict is a tie: the report is machine-made and review-required, and the person
still chooses and signs each tie in the console, exactly as before.
