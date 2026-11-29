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
The report says whether the request tracker was `read`, `missing` or had `no_contact_column` (also for a header-only
tracker without that column), and how many `contact_addresses` and trusted `contact_domains` it gave; a tracker that
cannot be read safely is refused (`link_evidence_tracker_invalid`, exit 2,
nothing written).
An existing `--out` file is refused (`out_exists`) and left as it is. A busy ledger or queue is refused with exit 2 and
nothing is written. If the ledger has no valid time for a message, its date is unknown and no request is left out by
date.

## Signals per message

| Signal | Meaning |
|---|---|
| `sender_kind` | `agency_portal`: the sender is under a records-portal host that only one agency uses. `records_portal`: the sender is under a portal host several agencies share, or on a known portal platform (the same vendor list the release-link register uses) that those agencies' hosts are on, so it cannot tell agencies apart. `agency_mail`: the sender matches a contact an agency lists in the project's request tracker (`MASTER-REQUEST-TRACKER.csv`, column `agency_contact`, read-only). Only `name@domain` addresses count. The contact cell is split on whitespace only, and every whole word that looks like a web link (it contains `/`, `\`, `?`, `=` or `&`, or has a `www.` label) is dropped before addresses are read. Commas and semicolons never split a word, so address-shaped text anywhere inside a link (a path or a query value) never counts, and a word that mixes a link and an address gives no contact at all. The sender's whole address matching a listed address (case ignored, plain ASCII only) is always a match (`agency_mail_match: address`). A whole mail domain counts only when it is a `.gov` or `.mil` domain, which only government bodies can register (`agency_mail_match: government_domain`; the closest domain wins; the exact address comes first). Any other domain - a shared or free mail provider, a city `.org`, a university, or any `.us` domain (the `.us` locality space also holds businesses and private schools) - gives no domain signal and counts only as the exact listed address, so an unrelated sender on the same domain is `other`. A contact several agencies list is shared by all of them. Its candidates are that agency's ledger requests; an agency the ledger does not know yet gives no candidate, and `contact_agencies_not_in_ledger` counts those. A portal host or platform match comes first. `own_mailbox` (a `--own-domain`, which also wins over a tracker contact), `other`, or `unknown` (no sender domain). Domains are never grouped by guessing from the number of labels. |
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

## In the console

The review page of each pending tie decision shows the same evidence above the choice: the verdict, the sender domain
and kind, the message date, how many later requests were left out, and each possible request with its submitted date.
A possible request is shown as offered only when signing the decision for it names that same agency and request (the
signed choice line); otherwise it says it is not offered for signing. The live console computes the evidence
read-only; a pinned export carries the rows computed at refresh time in their own file (`console-model/tie-evidence.json`,
`rows` keyed by decision id, shown only when its decision id and message hash match), never inside `queue.json`. A file
larger than 8 MiB is written as unavailable (`tie_evidence_too_large`), so the queue, its decisions and their signing text
stay readable. An older export, a ledger that could not be read at refresh time, or an oversize file shows "Evidence is
not available ... Refresh the export", never "no possible request". The
evidence is a hint: nothing is tied, queued or sent from it, and the choice list and signing are unchanged.
